# Selkies streaming (optional)

The Session modal's **Streaming** field chooses how the **Isolated** desktop reaches your browser:
**Guacamole (default)** or **Selkies**. Selkies is installed only by `deploy.sh --with-selkies`; on a host
without it the field does not appear and nothing here runs.

## What it is, and what it is not

- A *separate, lightweight desktop* per user, run **inside that user's own login session** (see "The per-session unit"): an Xvfb display with CPU (x264) encoding and either
  Selkies' own desktop shell (panel, taskbar, file manager) or one application, streamed to the browser over a
  single WebSocket. It is **not** your GNOME session and **not** the Isolated GNOME desktop that Guacamole
  shows. GNOME/KDE under Selkies would need Wayland and xdg-desktop-portal and is out of scope.
- **Isolated only.** The other scenarios (Virtual monitor, Console, Login screen, Wayland VNC, Remote RDP/VNC)
  stay Guacamole-only. For them the field is shown disabled with the reason "Selkies is only offered for the
  Isolated desktop; this session uses Guacamole."
- Software encoding only (no GPU/NVENC), WebSocket mode only (never WebRTC or dual mode: no UDP, no TURN, no
  ICE), audio only through a private per-session sink (since 1.13.1).
- Third-party code: Selkies is MPL-2.0 (https://github.com/selkies-project/selkies). The plugin pins release
  **2.3.0**.

## Data path

```
browser page (guac-rdp)            Cockpit HTTPS            root broker               Selkies (as the user)
 selkies-client.js  ──stream channel──▶ cockpit-bridge ──▶ /run/edy-rdp/selkies.sock ──▶ /run/user/<uid>/edy-rdp-selkies.sock
   key in memory only   (the page's own Cockpit connection)  SO_PEERCRED, HMAC key store    UNIX socket, basic auth injected by the broker
 sandboxed iframe guac-rdp-selkies (opaque origin) <-- ONE MessageChannel port --> the page: stream bytes only, never the key
```

No port is opened: `ss -tulnp` shows only Cockpit's. Everything between the browser and cockpit-ws is Cockpit's
own TLS session; the hops after cockpit-bridge are local UNIX sockets protected by file modes and `SO_PEERCRED`.

### TLS / post-quantum note

The stream rides **Cockpit's HTTPS connection** and nothing else. Whatever key exchange the browser and
cockpit-ws negotiate (including a hybrid post-quantum group such as X25519MLKEM768 when both ends and the TLS
library support it) protects the Selkies stream exactly as it protects the rest of Cockpit; this feature neither
adds a second TLS stack nor lowers the one in use. Because it is WebSocket mode there is no DTLS-SRTP leg (which
would not be post-quantum). The local hops (bridge, broker, Selkies) are not encrypted; they are same-host UNIX
sockets guarded by permissions and kernel peer credentials.

## Security model (the owner's requirements)

**Key, not credentials.** Each session gets a random per-session *key* (`secrets.token_urlsafe(32)`), minted only
for Selkies. No password, token or credential of the user is involved, and none is stored in the browser.

**No cookie.** cockpit-ws does not forward cookies to a bridge (verified in the spike), so a cookie cannot be the
credential. The key and the session handle live **only in the page's memory** (closures in `selkies-client.js`).
They are never written to a cookie, `localStorage`/`sessionStorage`, a URL, the DOM, a log line, or a global
property. The Selkies iframe cannot reach them either: its only handle on the page is
`window.parent.GuacSelkies.openStream()`, which hands back messages, not secrets. Cockpit's own `cockpit` cookie
remains the only cookie. (A script running in the guac-rdp page itself could still use `openStream` as the logged
in user; that is user-level, not cross-user.)

**What the key binding does and does not protect (be honest about it).** The binding keeps *other uids* and
callers that are not this user's own Cockpit bridge out of a session: another user, another Cockpit login, a
process that is not a bridge, or a stolen key replayed from elsewhere is `denied`. It does **not** separate code
running as the **same uid**: any process of that user can open its own Selkies socket directly (it is the user's own
desktop, and the password file is readable by that uid), and any script that runs in the guac-rdp page itself (an XSS in
this plugin, another Cockpit plugin loaded into the same origin) can ask the broker for the user's session, because
it speaks as that user. The Selkies *client* is the part this design does not trust, and it is therefore isolated
(next section).

**The Selkies client is sandboxed.** It is third-party code that needs a relaxed CSP, so it runs in
`<iframe sandbox="allow-scripts allow-pointer-lock">` with **no `allow-same-origin`**: an opaque origin that cannot reach
`parent.cockpit`/`top.cockpit` (including an elevated superuser channel), the page's DOM, cookies or storage, and cannot
open a Cockpit channel of its own. Sandbox tokens deliberately absent: `allow-same-origin` (the whole point),
`allow-top-navigation`, `allow-popups`, `allow-forms`, `allow-modals`, `allow-downloads`. `allow-pointer-lock` is granted since 1.13.4
(the "Capture mouse" button and the fullscreen auto-capture lock the pointer inside the frame; see the last section). Fullscreen and clipboard are Permissions-Policy
delegations (`allow="fullscreen; clipboard-read; clipboard-write"`), not sandbox tokens. Because cockpit-ws sends
`Cross-Origin-Resource-Policy: same-origin`, a sandboxed frame cannot load a single subresource by URL, so the frame
document (`selkies-web/index.html`) is a minimal **shell**: one inline script (`selkies/selkies-shell.js`, pinned by
SHA-256 in the CSP) that receives everything over a **MessagePort** the page hands over:

1. the shell posts `{selkiesReady: <nonce>}` (a one-time random value from the URL fragment) to the parent with the
   target origin pinned to the document URL's real origin;
2. the page accepts it only if `event.source` is that frame's window, `event.origin` is `"null"` (an opaque origin) and the
   nonce matches, once, and answers with a port; the shell accepts a port only from `window.parent` at the real origin, once;
3. the page fetches the client files, **verifies each against `selkies-files.json` (SHA-256)** and sends them over the port;
   the shell rewrites the modules' relative imports to `blob:` URLs and imports them in dependency order;
4. the client's one WebSocket URL (`/api/websockets`) is replaced by an object that can ask the page, over the port,
   for exactly: open a stream (path and sub-protocols validated against the same patterns the broker enforces), send bytes
   on a stream it opened, close it. Any other or malformed message, more than four streams, or an oversize message closes
   the bridge and every stream. **The page owns the Cockpit channel, the key and the session handle**; the frame never
   receives them. Real `localStorage`/`sessionStorage`/`document.cookie` throw in an opaque origin, so the shell installs
   in-memory stand-ins (client settings do not persist).

**The root broker** (`selkies/edy_rdp_selkies_broker.py`, unit `edy-rdp-selkies-broker.service`, socket
`/run/edy-rdp/selkies.sock`, mode 0660, group `cockpit-guac-rdp`, so only plugin users can even connect):

| rule | how |
|---|---|
| who is asking | `SO_PEERCRED`: uid and pid of the connecting cockpit-bridge; pid + `/proc/<pid>/stat` start time is the bridge identity |
| storage | only `HMAC-SHA256(secret, key)` and `HMAC(secret, session handle)`; the secret is random, in memory, and a restart invalidates every key and drops every stream |
| binding | each key is bound to uid, session-handle HMAC, bridge (pid, starttime) and expiry. Another user, another Cockpit login, or a recycled pid is `denied` |
| comparison | records are looked up by HMAC (the attacker never controls the lookup value) and every bound attribute is compared with `hmac.compare_digest`; a miss still runs the same comparisons against a dummy record |
| failures | every failure answers the single word `denied` (bad key, wrong user, wrong bridge, expired, revoked, unknown handle, bad path, locked out) |
| rate limit | per uid: 8 denials in 60 s lock that uid out for 60 s (answered `denied` too); other uids are unaffected |
| TTL | default 10 minutes (`EDY_RDP_SELKIES_AUTH_TTL`, 30-86400 s). The page **renews at half the TTL** (the old key is revoked), re-issues from the session handle if a renew is refused, and the key is **checked only at attach**: an expired key never drops a live stream, it only stops a *new* stream |
| revocation | keys, handles and streams are dropped when the session ends (explicit End session, unit stopped or restarted, idle for the mode's timer, `EDY_RDP_SELKIES_IDLE_TTL_LOGIN` / `_COMPANION`) and the keys and streams of a bridge are dropped when that bridge process exits |
| uid policy | `start` (and `probe`) refuse uid 0, uids outside `UID_MIN`..`UID_MAX` of `/etc/login.defs`, the relay account (`edy-relay`: its primary group is the socket group, so it can reach the socket), unknown uids and `nologin`/`false` shells, with the same `denied`; `edy-rdp-selkies-start prepare` and `run` apply the same rule (belt and braces) |
| resources | per-uid (16) and global (128) connection caps; the first byte of a request must arrive within 30 s, and every frame must be complete within 15 s of its first byte (an absolute deadline, so a dribbling client is cut off), at most 8 requests per short connection; declared sizes are capped (64 KiB control, 8 MiB data) before any buffer is allocated and read into one preallocated buffer; `probe` is cached 5 s; `start` is throttled to one per 2 s per uid; **successful** `issue`/`renew` are rate limited too (30 per minute per uid) |
| stream slots | `check_attach` reserves the slot under the broker lock; after the upstream connects the slot is re-validated against the live session generation, and a session that ended in between closes the reservation (nothing attaches to a dead session) |
| upstream peer | the socket is `/run/user/<uid>/edy-rdp-selkies.sock`, in the user's own runtime directory (so a user can still put a socket there; hence this check). After `connect()` and BEFORE any byte (the password) is sent, `SO_PEERCRED` of the upstream socket must be the session uid and its pid must belong to that uid (the same check guards the readiness probe), so a user cannot swap a socket of another uid into their runtime directory |
| WebSocket parsing | fragment state survives interleaved control frames; masked server frames, reserved bits, oversize or fragmented control frames, stray continuations and nested data frames are protocol errors that close the stream cleanly |
| supersede | **the newest attach takes over** (see "One desktop, one window" below): other pages' streams of the same uid and session get an explicit `superseded` control frame and are closed; audited as `supersede`, no secret in it |
| revoke | on `pagehide`/Disconnect the page sends a best-effort `revoke` for its key |
| upstream | the broker connects to the user's Selkies socket and injects HTTP basic auth read from a per-start random password file; that password never reaches the browser |
| audit | `AUDIT event=... uid=... result=...` lines (issue, renew, attach, detach, supersede, start, stop, session-end, lockout, bridge-exit) with only a uid, a **public handle**, a bridge pid and fixed words; never a key, handle or password |
| handles | session ids/handles are stored only as an HMAC. The admin surface (`list`, `stop`) speaks *public handles* (a different HMAC), never the secret handle |

The upstream password file `/run/edy-rdp-selkies-secret/<uid>.pw` is owned by **root:root**, mode 0600, with a
**POSIX ACL entry for that one uid** (`u:<uid>:r--`; needs `setfacl`, package `acl`, which `--with-selkies` installs) in a
root-owned directory. It is deliberately not group-readable: a user's primary group can be shared (domain hosts), an ACL
entry cannot. Selkies (the user) can read it, the broker (root) can read it, and the user can neither replace it nor point
it at another file. The broker opens it with `O_NOFOLLOW` and checks owner and mode on every attach.

## One desktop, one window (two logins of the same user)

A user has ONE Selkies session (one public handle), however many Cockpit logins or tabs open it, and Selkies itself allows one
primary client ("KILL: a new primary client connected"). Left alone, two pages fight: each reconnect kicks the other. The rule
is: **the newest attach takes over cleanly; the page that lost it does not come back by itself.**

- Each page generates a random `client` id (not a secret; 18 random bytes in a closure, never logged or shown) and sends it with
  every `attach`. The broker validates it (`[A-Za-z0-9_-]{8,64}`; anything else counts as "no id").
- `check_attach` (under the broker lock) marks every other live stream of the same uid and session whose id is present and
  different as superseded and audits `AUDIT event=supersede uid=.. result=ok pub=<public handle> bridge=<old pid> by=<new pid>`.
  After the new attach is accepted and BEFORE its upstream connects, the transport writes the control frame
  `{"superseded": true}` to each old stream (bounded to one second; writes to a page's connection are serialised so the notice
  cannot interleave with a data frame) and closes it. If Selkies drops the old upstream first, the stream's reader still sends
  the notice (the mark is set before the new upstream connects).
- A page's own reconnects and renewals carry the same id and never supersede anything. A legacy page (no id) neither supersedes
  nor is superseded, which is the old behaviour. Renew and issue never touch streams, so key renewal is not a re-attach.
- The page (`selkies-client.js`) turns the frame into a close with code 4001 / reason `superseded` and sets `state().superseded`.
  From then on `openStream` refuses locally, without any broker traffic, which also stops the Selkies client's own reconnect
  loop. `selkies-ui.js` tears the frame down and shows "This Selkies desktop was opened in another window or tab" with a
  **Take it back** button. The key keeps renewing. Clicking it clears the flag and opens a fresh frame; that attach supersedes
  the other page in the same way (newest wins again). Disconnect and End session work as before.
- Caveat: the old stream is closed before the new upstream is connected, so if the new attach then fails (Selkies unreachable),
  the older page has already been told it lost the desktop and offers Take it back.
- The broker's `Stream` objects carry the id only in memory; nothing about it reaches a log.

## The per-session unit (since 1.13.0: the user's own login session)

Until 1.12.x the desktop was a system unit `edy-rdp-selkies@<uid>.service` with `XDG_RUNTIME_DIR=/run/edy-rdp-selkies/<uid>` and a
**private** D-Bus session bus started by Selkies. There was no `org.freedesktop.systemd1` on that bus, so snap applications
(Steam: "cannot track application process"), Ptyxis (its shells run in systemd user scopes), `xdg-document-portal`'s `fusermount3`
(NoNewPrivileges/RestrictSUIDSGID) and `sudo` did not work, and `CPUQuota=150%`/`MemoryMax=2G`/`TasksMax=1024` were too small for games.
The owner's decision (2026-12-05): the desktop runs **like a login** (as over SSH or RDP).

**Mechanism: a USER unit in the user's own systemd user manager.** `/usr/lib/systemd/user/edy-rdp-selkies.service`
(`systemd/edy-rdp-selkies.user.service`), started and stopped only by the root broker with
`systemctl --user -M <login>@.host start|stop edy-rdp-selkies.service`, never enabled. Consequently every process of the desktop
(Xvfb, Selkies, its window manager, everything started from it) lives under `user@<uid>.service` with
`XDG_RUNTIME_DIR=/run/user/<uid>` and `DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/<uid>/bus`: the real bus, so snap tracking,
`systemd-run --user --scope`, portals and D-Bus activation work. Why not the alternatives: a system unit with `User=` can never join the
user manager's cgroup tree or its bus; `systemd-run --machine=` creates a transient unit with the same effect as the installed user
unit but nothing deploy/uninstall can see; a PAM-backed session (`machinectl shell`, `runuser -l`) would make the desktop a logind
session of its own, tie its life to a pty, and need setuid capabilities the broker deliberately lacks. `systemctl --user -M` needs
none of that: verified on edt1 as root under exactly the broker's capability set.

**Selkies' own bus.** `selkies session --host` (Selkies 2.3.0: "share the host's runtime directory, buses, and sound server instead of
starting the session's own") is passed by `edy-rdp-selkies-start run`; `DBUS_SESSION_BUS_ADDRESS` is also set explicitly and the
script refuses to run unless `XDG_RUNTIME_DIR` is `/run/user/<uid>` and `$XDG_RUNTIME_DIR/bus` exists. Audio goes through a
private null sink (see "Audio" below), so the host's sound output is never captured. The user manager's environment can carry the DISPLAY of the
user's local desktop: `run` unsets `DISPLAY`, `WAYLAND_DISPLAY`, `XAUTHORITY`, `SESSION_MANAGER` and the `XDG_SESSION_*`/GNOME session
variables so nothing started in the stream opens on the local screen.

**Audio (since 1.13.1).** `--host` shares the user's real PipeWire-pulse server, whose default sink is the physical output, so
audio is never captured from the default. With `EDY_RDP_SELKIES_AUDIO=on` (default) `run` unloads any stale `module-null-sink`
named `edy_rdp_selkies_<uid>`, loads a fresh one ("Remote desktop (Selkies)"), exports `PULSE_SINK=edy_rdp_selkies_<uid>` so
everything the desktop launches plays into it, and passes `--audio-device-name=edy_rdp_selkies_<uid>.monitor`. If `pactl` is
missing, no sound server answers or the module will not load, one line goes to stderr and the desktop starts with
`--audio-enabled=false`; it never falls back to the default monitor or a physical device. `reap` (ExecStopPost) unloads the
module by sink name. The host default sink is never changed. **Caveat:** an app already running on the user's local GNOME
desktop (single-instance, e.g. Steam) hands off to that instance and plays on the host's speakers, not into Selkies.
The iframe carries `allow="autoplay"`; the client still needs a click in its own document to start its AudioContext.
Microphone stays off.

**Who runs what.** The password and settings files need root, which a user unit does not have, so the broker (root) runs
`edy-rdp-selkies-start prepare <uid>` before the start and `cleanup` after the stop (it used `ExecStartPre=+`/`ExecStopPost=+` before).
`prepare` also writes `/run/edy-rdp-selkies-secret/<uid>.env` (root-owned, 0644, not a secret: just `EDY_RDP_SELKIES_BIN`,
`EDY_RDP_SELKIES_SESSION` and `EDY_RDP_SELKIES_AUDIO`, because the user cannot read `.env`). The broker unit gained `RuntimeDirectory=edy-rdp-selkies-secret`
(0755, preserved across a broker restart), `StateDirectory=edy-rdp-selkies`, `ProtectHome=read-only` instead of `yes` (which hides
`/run/user`), and `EDY_RDP_SELKIES_START=` (the helper path). It stays a hardened system service with `CapabilityBoundingSet=CAP_DAC_OVERRIDE CAP_DAC_READ_SEARCH`.

**The user manager must be running.** If the user has one (logged in, or lingering) it is used and never touched. If not, the broker
runs `loginctl enable-linger <uid>` for the **life of the desktop** (logind would otherwise stop a manager nobody holds a session on
and take the desktop with it) and records `/var/lib/edy-rdp-selkies/linger-<uid>`. When the desktop ends (End session, idle, failed
start) it runs `loginctl disable-linger`, which lets logind stop the manager if the user has no session. A marker left by a crash or
reboot is undone when the broker starts and the desktop is gone. A user who already lingers is never un-lingered. **Linger is not
enabled permanently.** If a user is logged in WITHOUT linger and logs out completely, logind stops their manager and the desktop ends
(as any login would); the broker notices within a few seconds and ends the session record.

**Liveness without a login session.** `systemctl -M` opens a short logind session each time, so the 2-second sweeper does not use it:
a desktop is alive while the listener on its socket answers (and is owned by the session uid, the same `SO_PEERCRED` rule as every
attach); its identity is `pid:starttime` of that listener, so a restart is a new identity. Three missed answers in a row end the session.

**Limits (`.env`, validated).** `EDY_RDP_SELKIES_CPU_QUOTA` (default empty = no quota), `EDY_RDP_SELKIES_MEMORY_MAX` (default empty = no
limit; or `8G`, `50%`, `infinity`), `EDY_RDP_SELKIES_TASKS_MAX` (default `16384`; or a number, `%`, `infinity`, empty = no limit). They are applied at every
start with `systemctl --user set-property --runtime`, so a removed limit is cleared. A value that is not exactly one of those forms is
rejected, not repaired: the broker logs it, `probe` answers `usable: false, reason: bad-limit-settings`, and no desktop starts. A limit
you set that cannot be applied (for example a controller not delegated to `user@.service`) refuses the start; the shipped defaults are best effort.
No default memory ceiling: a game-capable desktop cannot guess a number that is right on every host, and the user's own login has none.

**Stopping.** `systemctl stop` kills the unit's cgroup (`KillMode=control-group`). Snap apps and `systemd-run --scope` shells live in
their own scopes, outside it, so `ExecStopPost` runs `edy-rdp-selkies-start reap`, which kills every process of the user that
carries this run's `EDY_RDP_SELKIES_INVOCATION` in its environment. Best effort: a program that scrubs its environment, or a service
started by D-Bus activation (it gets the user manager's environment), is not found.

**Known, accepted catch.** The bus and the user manager are the user's real ones, so a single-instance application that is already
running in the user's **local GNOME desktop** (Steam, Ptyxis, ...) hands off to that instance and opens THERE, not in the stream.
Not fixed.

**What changed in the hardening, honestly.** Removed from the desktop processes: `NoNewPrivileges`, `RestrictSUIDSGID`,
`ProtectSystem=full`, `PrivateTmp`, `ProtectControlGroups`, `RestrictAddressFamilies`, `LockPersonality`, `UMask=0077`, the private
runtime directory and the private bus, and the fixed CPU/memory/task ceilings. The desktop is as powerful as the user's SSH login (it
can `sudo` if the user may, run snaps, create user units, reach the user's real bus and every other app on it). It always was the
user's own uid; it no longer has a sandbox *around* that uid. Kept, and what protects **other** users and the host: it runs as the
user, never as root or the relay account (uid policy in the broker and the script); no TCP or UDP port (WebSocket on a UNIX socket in the user's
`0700` runtime directory, `SO_PEERCRED`-checked before any byte is sent); Selkies' basic-auth password is per start, root-owned 0600 with an
ACL for that one uid, never readable by another uid; every key/binding rule of the broker; the Selkies feature flags below; the broker
itself is unchanged in privilege and stays hardened. `Restart=no`, `KillMode=control-group`, `TimeoutStopSec=15` remain.

**Rollback.** `install.sh` removes the obsolete `edy-rdp-selkies@.service` and places the user unit through `SYSFILES`; `--uninstall`
removes both, stops each user's desktop and undoes broker-enabled linger. Re-deploying an OLDER payload brings its template unit back
(its own `install.sh` places it); the new `/usr/lib/systemd/user/edy-rdp-selkies.service` stays as an unused file the old code never
starts (delete it by hand or `--uninstall` the newer payload first). `deploy.sh --with-selkies` stops leftover `edy-rdp-selkies@*` instances.

Selkies is started as `selkies session --mode=websockets --use-cpu=true --encoder=h264enc,h265enc,vp8enc,vp9enc,av1enc,jpeg --unix-socket=...` (the list is explained in "Encoder choice" below).
Flags turned **off** for v1 (explicit on the command line so a changed upstream default cannot turn one back on):

| flag | why |
|---|---|
| `--mode=websockets --enable-dual-mode=false` | WebSocket over Cockpit's HTTPS only; no WebRTC, no UDP, no ICE/TURN, no mode switch in the UI |
| `--audio-enabled=true --audio-on-start=true --audio-device-name=edy_rdp_selkies_<uid>.monitor` (or `--audio-enabled=false` when `EDY_RDP_SELKIES_AUDIO=off` or the sink cannot be made) | desktop sound from the private per-session sink only, never the default monitor |
| `--microphone-enabled=false` | no microphone uplink |
| `--webcam-enabled=false` | no camera uplink |
| `--gamepad-enabled=false --uinput-gamepad=false --publish-input-devices=false` | no gamepads, no `/dev/uinput`, no evdev mirroring |
| `--printing-enabled=false` | no CUPS print queue handed to the browser |
| `--file-transfers=none` | no upload/download (would need the `/api/*` fetch shim too) |
| `--command-enabled=false` | no command messages (off by default upstream; explicit) |
| `--enable-sharing=false --enable-collab=false --enable-shared=false --enable-player2/3/4=false` | one controller only: no share links, no viewers, no collaborators |
| `--second-screen=false` | single display |
| `--pelorus=false` | the built-in AI desktop agent API is off |
| `--enable-metrics-http=false` | no metrics endpoint |
| `--ui-show-core-buttons=false --ui-show-logo=false` and `--ui-sidebar-show-{files,apps,sharing,gamepads,webcam,audio-settings}=false` | the core buttons, the logo and the unused sections are hidden. The *Apps* panel would also fetch a remote catalog |
| `--ui-show-sidebar=true` (1.25.4) | the Selkies settings sidebar and its dock toggle stay available (Video Settings, Screen, Stats, Clipboard, Shortcuts) beside the guac-rdp toolbar (Fullscreen, Disconnect, End session, key status). It was `false` until 1.25.3, but the client never received the server settings before 1.25.3 and so showed the sidebar anyway; 1.25.3 made the flag take effect and removed it |

Left on: `--enable-resize=true` (the remote screen follows the browser window) and `--enable-clipboard=true`
(both directions, browser permission prompts apply). `--basic-auth` is on with the per-start password.

## Apps stay on the Selkies display, and "Log off remote desktop" (1.13.2)

**X11 only.** The desktop shares the user's real runtime directory, which also holds the PHYSICAL GNOME session's
`wayland-0` socket. Unsetting `WAYLAND_DISPLAY` is not enough: libwayland falls back to the default name `wayland-0`, so GTK4 /
libadwaita apps (Ptyxis, Resources) launched inside the desktop opened on the host's monitor (X11-only apps such as Steam were fine).
`run` now exports `GDK_BACKEND=x11 QT_QPA_PLATFORM=xcb SDL_VIDEODRIVER=x11 MOZ_ENABLE_WAYLAND=0 ELECTRON_OZONE_PLATFORM_HINT=x11
CLUTTER_BACKEND=x11 XDG_SESSION_TYPE=x11` and sets `WAYLAND_DISPLAY` to `$XDG_RUNTIME_DIR/edy-rdp-selkies-no-wayland`, a regular
empty file (never a `wayland-N` name), so a raw libwayland client fails instead of reaching `wayland-0`. Verified live as a test
account: Selkies still picks its X11 backend with that `WAYLAND_DISPLAY` set, and Ptyxis and Resources (GTK4) windows appear on the
Selkies Xvfb (`xwininfo -root -tree`). Limit: a single-instance app (GApplication / D-Bus activated) that is ALREADY running on the
physical desktop still opens there, because the session bus is shared on purpose (snap tracking, systemd scopes).

**No desktop portals (1.17.1).** For This login, `run` and `run-app` also export `GDK_DEBUG=no-portals` (appended to an existing `GDK_DEBUG` with a comma),
`GTK_USE_PORTAL=0`, `GIO_USE_PORTALS=0` and (1.17.2) `ADW_DISABLE_PORTAL=1`. The user manager has no `DISPLAY`, so D-Bus activation of `xdg-desktop-portal-gtk`
fails ("cannot open display:") and a GTK app then waits for the portal calls ("Cannot get portal org.freedesktop.host.portal.Registry /
Inhibit version: Timeout was reached"); gnome-calculator needed over 25 s for its first window. GTK4's `gdk_display_should_use_portal()`
returns false for `no-portals` before it probes or registers with a portal. We deliberately do NOT import `DISPLAY` into the user manager
(`systemctl --user set-environment`, `dbus-update-activation-environment`): that would point the portals and every other activated service of the
user's real session at the Selkies display.

`ADW_DISABLE_PORTAL=1` (1.17.2) is libadwaita's own switch: `AdwSettingsImplPortal` reads the Settings portal regardless of GDK's `no-portals`
(gnome-calculator still needed 29 s); libadwaita `src/adw-settings-impl.c`, `adw_get_disable_portal()` = `g_getenv ("ADW_DISABLE_PORTAL")` starting with `1`, checked at
the top of `adw_settings_impl_portal_new()`. Companions do not set it.

**Portals per mode, snap X access, companion activation environment (1.17.1).**
- *This login*: no portals (above); the user manager is never given `DISPLAY`.
- *Companion*: the account's user manager exists only for Selkies, so there the portals KEEP working (the snap file chooser goes through
  them) and the `no-portals` variables are not set. Once Xvfb is up, `edy-rdp-selkies-start` imports `DISPLAY`, `XAUTHORITY`,
  `XDG_SESSION_TYPE=x11`, `GDK_BACKEND=x11` and `QT_QPA_PLATFORM=xcb` with `systemctl --user import-environment` and
  `dbus-update-activation-environment --systemd`, so xdg-desktop-portal(-gtk) and the D-Bus-activated gnome-terminal server start at once
  instead of timing out after 120 s. 1.17.2: the import is synchronous and happens BEFORE the program: for an application the launcher runs `edy-rdp-selkies-start x11-activate-app` (after the cookie copy, before the window manager and the program; both commands bounded to 5 s, then a warning), for a desktop the helper imports first, before the xhost grant. A stuck `xdg-desktop-portal(-gtk)` (failed or activating) of the companion's manager is `reset-failed` and stopped first. `reap` removes them again (or hands them to the next running Selkies session of that account).
  The activation environment holds ONE display: the desktop's if it runs, else the newest application's; a portal dialog of another
  application may open on the other display (known limitation of one user manager shared by several sessions).
- *Snap apps and the X cookie*: Selkies' Xvfb is started with `-auth $XDG_RUNTIME_DIR/Xauthority` (not configurable) and every child
  inherits that `XAUTHORITY`. The snap AppArmor profiles do not allow that name (kernel log: `DENIED ... name="/run/user/1010/Xauthority"`
  for libreoffice, audacity, cumulonimbus). They allow `owner /run/user/[0-9]*/xauth_* r,` (snapd's x11/desktop interface; read it in
  `/var/lib/snapd/apparmor/profiles/snap.<snap>.<app>`). So every session (desktop and application, This login and companion) makes a 0600
  copy `/run/user/<uid>/xauth_edy-rdp-selkies[-app-<id>]`, the application launcher points `XAUTHORITY` at it for its children, and
  `xhost +SI:localuser:<user>` is added on that private display so apps the desktop panel starts need no cookie at all (`xhost` comes
  from x11-xserver-utils; best effort). Both are removed with the session. Verified against a scratch Selkies: a client without a cookie
  is refused before the grant and accepted after it.
  **Per-session cookie (1.19.2).** Selkies' own file is shared by every session of the uid and rewritten by each new one, and its single
  wild entry is not matched by python-xlib. Each session therefore first derives `/run/user/<uid>/edy-rdp-selkies/<desktop|app-ID>.xauth`
  (folder 0700, file 0600; the cookie as FamilyLocal hostname + display number, and as wild) and the snap copy above is made from that
  file; the launcher, the window manager, Close app and the activation environment use it; it is removed with the session.

**Snap apps (1.13.8).** `selkies session` does not pass our `WAYLAND_DISPLAY` sentinel through to `selkies-desktop` (GDK_BACKEND and
XDG_SESSION_TYPE do survive), so the sentinel alone protected nothing. The snapcraft gnome `desktop-launch` (LibreOffice snap) then defaulted to
`wayland-0`, found the physical session's socket and exported `GDK_BACKEND=wayland`, `QT_QPA_PLATFORM=wayland-egl`, `WAYLAND_DISPLAY=wayland-0`,
so the app opened on the physical screen. `run` now also exports `DISABLE_WAYLAND=1`, which that launcher (and the kf6-core24 `desktop-launch6`) checks
to skip the wayland detection. Already-running single-instance apps on the physical desktop still open there.

**Firefox (1.13.8).** The Firefox snap that runs on the physical desktop shares the session bus, so a launch from Selkies opened a window in THAT
instance. The Selkies-only entry `firefox_firefox.desktop` (same id as the snap's, so it shadows it only inside Selkies: menu, favorites, `xdg-open`
and default-browser links) runs `edy-rdp-selkies-firefox`, which creates the Firefox profile `selkies` once and runs `firefox -P selkies`. The profile
is separate: its own bookmarks, history and logins, unless the user signs in to Firefox Sync. The physical Firefox and its profile are untouched. A second
launch opens a window in the running selkies instance (`--new-instance` would fail with "already running"). The snap cannot read the Selkies X cookie, so
the wrapper copies it to `~/snap/firefox/common/.edy-rdp-selkies-xauthority` (0600) and points `XAUTHORITY` there.

**Panel button and hidden entries (1.13.8).** `run` adds `edy-rdp-selkies-logoff` to `launchers` in `~/.config/selkies-desktop/config` (comma
or space separated desktop-file ids, empty by default), keeping the user's own entries. `SELKIES_DESKTOP_LAUNCHERS` has no effect because
`selkies session` starts the panel with its own environment. `org.gnome.Settings` and `org.gnome.Shell.Extensions` are shadowed with `NoDisplay=true`
(they configure the physical GNOME session); no other menu entry runs a logout, shutdown or session-quit command. A terminal in the desktop can still
run anything the user can, which is by design.

**Log off.** The panel has no logout entry. `edy-rdp-selkies-logoff` (libexec) runs as the user inside the desktop, asks the broker
(`/run/edy-rdp/selkies.sock`, peer credentials) for `list`, and sends `stop` by public handle for the entry whose uid is its own,
never another user's; it does not call systemctl (the broker owns linger and secret cleanup). Its launcher
`/usr/share/edy-rdp/selkies-desktop/applications/edy-rdp-selkies-logoff.desktop` ("Log off remote desktop") sits in a data dir that `run`
prepends to `XDG_DATA_DIRS`; it is deliberately NOT in `/usr/share/applications`, so the physical GNOME menu never shows it.
The Cockpit page notices the stream closing, asks the broker whether the desktop still exists, and says "Your Selkies desktop was
logged off" with Connect enabled, instead of reconnecting (a reconnect would start a new desktop).

**Lock and Suspend (OPEN, unverified).** The Selkies panel (`selkies-desktop`) shows Lock and Suspend entries. What they call is not
visible in the binary (no `login1`, `loginctl`, `systemctl` string; probably built at run time) and the panel has no documented key to
hide them. The desktop shares the user's real session bus and logind, so they may lock the PHYSICAL session or suspend the host. Do not
use them until checked; see todo.md.

## The Session modal "Streaming" selector (1.13.2)

The select is never disabled while Selkies is installed. Per Session target Guacamole is always selectable and its option names what it
does (Isolated: "Guacamole — GNOME Remote Login (RDP)"; virtual, console, greeter, remote: "Guacamole (RDP)"; wayland-vnc, vnc: "Guacamole
(VNC)"). Selkies is selectable only for Isolated and only when the probe says usable; elsewhere the option is shown disabled with the reason
in its text. A choice that becomes disabled falls back to Guacamole. While a session is connected the choice may change; it applies on the
next Connect. The pick is remembered per target while the page is open and the existing control persistence (`stream`) restores the last one.

## Separate account ("Use companion account", 1.14.0)

The Session modal has a **Use companion account** toggle (beside Clipboard and Sound). With Isolated + Selkies it runs the Selkies desktop as a separate
account `<user>-selkies` (e.g. `eddie-selkies`) instead of inside your login. That is a real second session: its own D-Bus, sound server, runtime directory
and user systemd, so single-instance apps, notifications, polkit/portal dialogs and GNOME Log Out never touch your physical session. Snaps work (a normal uid).
The full design and the owner's decisions are in `docs/SELKIES-MODES.md`. Where the toggle can apply is the `companion` field of `schema/session-types.json`
(evaluated by sessionform.js, docs/SESSION-FORM.md): Isolated + Selkies only; everything else shows it disabled with the reason ("Coming later: ..." / "Not applicable: ...").

**Owner decisions (2026-12-06, binding)**
1. Name `<username>-selkies`; a normal uid >= 1000, home under /home, shell /bin/bash.
2. The companion joins the user's MAIN group (supplementary), which gives it group read of the user's home (accepted), plus `render` and `video`. Never `sudo`,
   `adm`, or any admin or cockpit-guac-rdp group.
3. Created ONLY by this tooling (the broker op `companion-enable`, from the Session modal). The password is random (Python `secrets`), set through
   `chpasswd` on stdin, and never logged, stored, returned or shown. You reach the companion desktop with your OWN Cockpit login: the broker maps your SO_PEERCRED
   uid to the companion in `/etc/edy-rdp/companions` (`<uid> <companion-uid> <name>`, root 0644, written atomically; ignored unless root-owned and not
   group/other writable). The account is hidden from the GDM list and denied over SSH when that can be done safely.

**Broker ops** (all keyed by SO_PEERCRED; a user can only act on their own companion): `companion-status` -> `{exists, name, uid, mapped, shared_dir, group, ...}`;
`companion-enable` (idempotent); `companion-disable`; and `start` with `mode: "companion"` (`login` is the default and unchanged). One desktop per (user, mode);
supersede, idle TTL and cleanup treat both modes. A caller that is a mapped companion may only `list` and `stop` the companion desktop it runs (what
"Log off remote desktop" inside it does); it gets an ACL for that one uid on `/run/edy-rdp/selkies.sock` and `/run/edy-rdp` (x only) when the desktop starts.

**Admin gate.** None beyond the broker's existing uid policy (a cockpit-guac-rdp member who is a real login account). The "Proving administrator mode" proof
(`registerSession(needAdmin)`: a challenge file only a superuser Cockpit channel can read, echoed to the relay's in-memory token table) can only be verified by the relay;
the broker cannot check it cheaply, and a new scheme was not invented.

**Host changes made by `companion-enable`** (each idempotent; all done by the one-shot unit below): `useradd --create-home --user-group --shell /bin/bash --groups <main group>,render,video <user>-selkies`;
`chpasswd` (random, stdin); the mapping file `/etc/edy-rdp/companions`; `/var/lib/AccountsService/users/<name>` with `SystemAccount=true` (only if that directory exists);
`/etc/ssh/sshd_config.d/00-edy-rdp-selkies-companions.conf` with `DenyUsers` (only if the directory exists and sshd_config includes it; `sshd -t` must pass or it is rolled back; then `systemctl reload ssh`);
`~/Remote-Shared` in the real user's home (only if missing; group = main group, mode 2770, default ACL `g::rwx`; the home itself is never chmod'ed);
in the companion's home the symlinks `Remote-Shared` and `<user>-home` (to the real home from the passwd entry; never overwriting anything) and
`~/.config/gtk-3.0/bookmarks` lines for both (only if missing). The companion can browse the real home read-only, except group-writable places such as `Remote-Shared`.
On each desktop start it also sets the password file ACL for the companion uid, enables linger for it (undone when the desktop stops, like today) and starts
`edy-rdp-selkies.service` in `<name>@.host`; the socket is `/run/user/<companion uid>/edy-rdp-selkies.sock`.

**Disable and delete.** `companion-disable` stops the companion desktop, locks the password (`usermod --lock`), removes the ACLs and moves the mapping to
`/etc/edy-rdp/companions.disabled`. It keeps the account and its home; enabling again unlocks and re-randomizes the password. Deleting is a manual administrator
step, in this order: disable it; `sudo loginctl terminate-user <name>`; `sudo userdel --remove <name>` (add `--force` only if you are sure); delete its line from
`/etc/edy-rdp/companions.disabled`; remove `/var/lib/AccountsService/users/<name>`; remove the name from `/etc/ssh/sshd_config.d/00-edy-rdp-selkies-companions.conf`
(and `sshd -t && systemctl reload ssh`). `~/Remote-Shared` in the real home is yours and is left alone.

**Name collisions.** If `<user>-selkies` exists but is in neither mapping file for that user (with the same uid), `companion-enable` refuses with `name-collision`; it never adopts.
A user whose main group is administrative or a shared system group (gid below UID_MIN) is refused (`main-group-unsuitable`).

**Not built yet** (shown disabled): Isolated + Guacamole (needs a managed credential for the companion, which is never presented); Wayland desktop (VNC)
(the relay's sway unit, gate and port are keyed by the caller's uid). See `todo.md`.

**Where provisioning runs (the broker's sandbox is NOT widened).** `companion-enable` / `companion-disable` do not create anything in the long-running broker.
The broker (checking the caller by SO_PEERCRED as for every op) starts a ONE-SHOT unit for the caller's own uid only:
`systemctl start --wait edy-rdp-selkies-companion-enable@<uid>.service` (or `-disable@`; the action is fixed by which template it is, not by any file a user can write).
The unit runs `edy-rdp-selkies-companion`, which re-validates everything itself (the instance is trusted only as a decimal uid; uid policy, cockpit-guac-rdp membership,
name derivation, collisions, main-group rule, forbidden groups; it refuses a companion account as a subject), reuses the functions in `selkies/edy_rdp_companion.py`
(shared with the broker), and writes the result words (never a password) to `/run/edy-rdp-selkies-secret/companion-<uid>.json` (root, 0600), which the broker reads,
sanitizes to fixed keys and deletes. The one-shot has the extra rights provisioning needs (CAP_CHOWN/FOWNER/FSETID/AUDIT_WRITE besides the broker's two; `/etc`, `/home`,
`/var/lib/AccountsService`, `/var/log`, `/var/mail` writable) and otherwise the broker's hardening (NoNewPrivileges, ProtectSystem=strict, PrivateTmp, ProtectKernel*, AF_UNIX only).
`edy-rdp-selkies-broker.service` keeps exactly its previous `CapabilityBoundingSet` and `ReadWritePaths` (a test asserts it). The per-start actions stay in the broker because they
fit its existing rights: linger and the password-file ACL are the same calls as login mode, and the socket/`/run/edy-rdp` ACLs are `setfacl` on root-owned files under
`/run/edy-rdp`, which is already in its `ReadWritePaths` (root owns them, so no CAP_FOWNER). They are re-applied at every companion desktop start because `/run/edy-rdp` is recreated at boot.
`companion-disable` stops the companion desktop in the broker first, then the one-shot locks the password and moves the mapping. Not yet live-tested.

## The plugin side

- `selkies-client.js` — broker client (start, issue, renew timer at half TTL, re-issue, stream open, release/end,
  pagehide cleanup). Pure logic, unit-tested in node.
- `selkies-ui.js` — the Streaming field, the toolbar, iframe, reconnect with backoff (3 s grace for the client's
  own reconnect, then reload with 1-2-4-8-16-30 s delays, 6 tries), Dependencies-tab rows.
- `selkies-web/` — a **second Cockpit package** (`/usr/share/cockpit/guac-rdp-selkies`): the Selkies 2.3.0 web
  client files, unmodified, as plain data files, plus the generated sandbox shell `index.html`, `selkies-files.json`
  (entry order and the SHA-256 of every file) and `manifest.json` (its CSP). It is a separate package because Cockpit
  sets CSP per package: **the guac-rdp page keeps Cockpit's default CSP**; only the iframe package differs.
  Its CSP is `default-src 'none'; script-src 'sha256-<shell>' blob:; style-src 'unsafe-inline' blob:; img-src blob: data:;
  media-src blob: data:; worker-src blob:; font-src data:; connect-src blob: data:; base-uri 'none'; form-action 'none';
  frame-ancestors 'self'`. Measured against Selkies 2.3.0: **no `unsafe-eval`** and no `unsafe-inline` for scripts are
  needed (the spike assumed otherwise); no `ws:`/`wss:`/`http:` anywhere (the only transport is the port). What has to
  stay: `style-src 'unsafe-inline'` (the client sets style attributes; without it the console fills with violations
  and styling is lost) and `blob:`/`data:` for the modules the shell builds, workers, video frames and images. The
  client's `api/status` probe is blocked by CSP instead of answering 404 and it falls back the same way; this is the ONE
  refusal a normal load still logs (documented, expected). Everything else the client would try that the CSP refuses is
  handled in the shell, not by widening the CSP and not by editing the third-party bundle (it stays byte for byte as
  released; `NOTICE.txt` is accurate):
  - the Inter `@font-face` rules (font files that are not shipped) are removed when the shell injects the stylesheets, so the
    client falls back to system fonts and nothing asks for a font;
  - the client's `manifest.json`, self-`index.html` (update probe) and `/api/websockets` (pre-reconnect probe) fetches are
    failed locally by a `fetch` stand-in with the same outcome the CSP gave (a rejected promise, which the client treats as
    "ignore / no update / retry"), but without a network attempt and so without a refusal in the console. Only those three
    shapes on the document's own host are caught; `api/status` and everything else reach the browser unchanged;
  - the client builds its audio worklets from `data:text/javascript` URLs, which `script-src` refuses ("Unable to load a
    worklet's module", logged as "Error initializing Playback AudioWorklet" even though audio is off). `AudioWorklet.addModule`
    is wrapped so such a URL is decoded and loaded from a `blob:` URL instead (same hash-verified source, `blob:` is already
    allowed). No `data:` was added to `script-src`.
  `tests/selkies-e2e` asserts that a normal load logs no CSP refusal except `api/status` and no AudioWorklet error.
- **Version match.** `selkies-web/VERSION` must equal the installed server version and the plugin's pinned
  release. The broker's `probe` checks all three; on a mismatch the field is shown disabled with the reason, and
  the Dependencies tab shows the versions. Never copy a client from one Selkies release to a server of another.
- Refreshing the client when the pin moves: `selkies/edy-rdp-selkies-client-refresh.py --out selkies-web` (as an
  unprivileged user, on a host with the new Selkies; it crawls the client, rebuilds the shell, hashes and CSP;
  `--rebuild` redoes only the shell after editing `selkies/selkies-shell.js`), then bump `PINNED_VERSION` in the broker
  and the hashes in `deploy.sh`. `tests/js/selkies_shell.test.js` fails if the inlined shell, its CSP hash or any file hash
  drifts, or if the client's import graph stops being resolvable by the shell.
  **Our changes to Selkies are catalogued and checked** (`upstream/selkies/`, `scripts/upstream-patches check|rebase`): the refresh
  stops while a run-time adapter's anchors or a server dependency is broken by the new release. Full procedure for a bump:
  `docs/UPSTREAM-PATCHES.md`.

## Install

```
sudo ./deploy.sh --with-users --with-selkies
```

The pins: the SHA-256 values in `deploy.sh` were copied from the **same GitHub release page** the package is
downloaded from (and re-computed from the downloaded `.deb`). Upstream publishes no detached signature that this
installer verifies, so the pin protects against corruption and a later change of the asset, not against a compromise
of the release itself at the time the pin was taken. Re-derive them independently before bumping.

Downloads the `.deb` (amd64/arm64) or `.rpm` (x86_64/aarch64) of release 2.3.0 from
`github.com/selkies-project/selkies/releases/download/2.3.0/`, verifies its **hard-coded SHA-256** (a mismatch
refuses and installs nothing), installs it, and enables `edy-rdp-selkies.socket`. `--selkies-pkg FILE` uses a
local copy, still verified against the same pin. No pip. It also installs `acl` (for `setfacl`) when missing. Without the flag nothing changes: the broker, unit files
and client are placed on every install (so a later `--with-selkies` needs no re-deploy) but nothing is enabled.
Users must be in group `cockpit-guac-rdp`, like the rest of the plugin.

Settings (`.env`, see `.envdefault`): `EDY_RDP_SELKIES_AUTH_TTL`, `EDY_RDP_SELKIES_IDLE_TTL`,
`EDY_RDP_SELKIES_CPU_QUOTA`, `EDY_RDP_SELKIES_MEMORY_MAX`, `EDY_RDP_SELKIES_TASKS_MAX`, `EDY_RDP_SELKIES_SESSION` (`desktop` or one program),
`EDY_RDP_SELKIES_AUDIO` (`on`|`off`, default `on`), `EDY_RDP_SELKIES_BIN`. Apply with `systemctl restart edy-rdp-selkies-broker.service`.

Timer settings (details: `docs/SELKIES-MODES.md`, section 10):

| Setting | Default | Meaning |
|---|---|---|
| `EDY_RDP_SELKIES_IDLE_TTL` | 900 | fallback disconnected timer (s, min 60) for any mode whose own setting is unset |
| `EDY_RDP_SELKIES_IDLE_TTL_LOGIN` | 900 | disconnected timer of This login |
| `EDY_RDP_SELKIES_IDLE_TTL_COMPANION` | 3600 | disconnected timer of the Separate account desktop |
| `EDY_RDP_SELKIES_INPUT_IDLE_TTL_<MODE>` | 0 (off) | no-input timer while connected (0 or 60-604800) |
| `EDY_RDP_SELKIES_MAX_LIFETIME_<MODE>` | 0 (off) | maximum lifetime from start (0 or 60-604800) |
| `..._PRIVATE`, `..._PERSONAL` of each | 900/3600/0/0 | parsed now for the container phase; no effect yet |
| `EDY_RDP_SELKIES_IDLE_WARN` | 300 | seconds before cleanup the page warns (min 30; at most half of a timer) |
| `EDY_RDP_SELKIES_MAX_DISCONNECTED`, `_MAX_INPUT_IDLE`, `_MAX_LIFETIME` | 0 (no cap) | server-side caps on what a session may ask for (per-user policies are a later phase) |
| `EDY_RDP_SELKIES_ALLOW_KEEP_RUNNING` | 1 | allow the per-session Keep Running toggle |

Broker ops: `start` takes an optional `timers` ({disconnected, input, lifetime in seconds, keep}); `set-timers` ({session | public, timers}) changes a running desktop (owner, or an administrator by public handle; never a companion caller). Running sessions' timer settings are kept in `/run/edy-rdp/selkies-sessions.json` (root, 0600) so a broker restart does not forget them.

`list` rows and `probe`'s `modes.<mode>` carry `idle_ttl`, `idle_left` (null while a stream is attached), `warn`, `keep`, `input_*`, `life_*` and `overrides`.

## Tests

- `selkies/test_selkies_broker.py` (in `run_tests.sh`): issue, renew, attach, every deny case, rate limit,
  revocation (stop, unit gone, restart, bridge exit, idle), no secrets in logs, a real-socket relay against a fake
  Selkies (including upstream password injection), secret-file checks.
- `tests/js/selkies_client.test.js` (in `run_tests.sh`): framing, half-TTL renewal, re-issue, nothing touches
  storage/cookies/URL, the facade exposes no secret, supersede handling (no local re-attach, Take it back, renewals are not
  attaches). `tests/js/selkies_shell.test.js`: the shell helpers (self-fetch filter, font stripping, data: worklets), hashes.
- `tests/selkies-e2e/run-container-e2e.sh`: a throwaway rootless-podman container with Cockpit, `deploy.sh
  --with-selkies`, and Playwright: Session modal, desktop, typing, inside the desktop `systemctl --user is-system-running` answers and `systemd-run --user --scope true` succeeds on the user's real bus, TTL renewal, a second user, leak scan, no CSP refusal / AudioWorklet error on load, a second login of the same
  user superseding the first (no ping-pong, Take it back).

## Shims (1.18.0)

The one-off adjustments of this document (X11 only, no portals in This login, the activation environment of the Separate account, the
snap-readable X cookie, Firefox's own profile, hiding GNOME Settings, the "Log off remote desktop" launcher) are YAML **shims** now:
`shims/*.yaml` checked against `schema/shim.json`, run by `edy-rdp-selkies-shim`. The start script keeps only the account checks, the
password and application files, the audio sink and the `exec` of Selkies; its `run` phase asks `edy-rdp-selkies-shim user env` for the
variables to set and exits 3 if a shipped shim does not load. Root steps (idmapped mounts for Steam, the shared library folder) run in the
one-shot unit `edy-rdp-selkies-shim@.service` started by the broker. Everything is in `docs/SHIMS.md`; the behaviour of each mode is pinned
by `tests/golden/modes.json`.

## One application instead of the desktop (1.17.0)

The same broker, unit, frame and key handling stream a single application: see `docs/APPS.md` (the Applications tab, the profile, the
`edy-rdp-selkies-app@<id>.service` template, `prepare-app`/`run-app`/`cleanup-app`/`reap-app` phases of `edy-rdp-selkies-start`, the launcher
`edy-rdp-selkies-app-exec`, window managers). Broker ops `start` (with `app` or `catalog`) and `resume`; settings `EDY_RDP_SELKIES_MAX_APPS` and
`EDY_RDP_SELKIES_APP_WM`. The desktop path is unchanged except: the per-user stream cap allows the desktop plus the applications, `stop` releases the
user's lingering manager only when nothing else of that user is running, and `probe` and `list` carry the extra application fields.

## Encoder choice (1.25.6)

**Video Settings has an Encoder menu.** The start script passes `--encoder=h264enc,h265enc,vp8enc,vp9enc,av1enc,jpeg`. A list is an allow-list and its
first entry is the default, so every new desktop and every single-application session starts on **H.264 on the CPU** (`--use-cpu=true` is unchanged)
and the user can pick another encoder in Video Settings. A single value (the old `--encoder=h264enc`) makes Selkies send
`encoder {allowed:["h264enc"], overridden:true}` and the client then draws no Encoder menu at all. Leaving the flag out also offers all six, but then the
default is whatever Selkies ships; the list pins it.

**CPU cost.** Every encoder runs in software on the CPU unless the GPU takes it, so a choice other than H.264 costs more host CPU for the same picture.
Measured at about 1590x990 with a moving 30 fps picture (percent of one core, the whole Selkies unit including its Xvfb): H.264 about 40, VP8 about 40,
JPEG about 40, AV1 about 70, H.265 about 70, VP9 about 110 (8 threads). A pick of VP9, AV1 or H.265 is a real load on a shared host; H.264 stays the cheap default.
The client greys out an encoder its browser cannot decode (for example "H.265 (Unsupported Browser)" in Chromium builds without HEVC).

**What is remembered.** The sandboxed frame keeps nothing between visits (its storage is in-memory), but the server keeps the last chosen encoder for
the life of the desktop, so a reconnect to the same desktop resumes on it and the next new desktop starts on H.264 again. A browser that cannot decode the
encoder it is given steps to one it can decode by itself (measured: H.265 to H.264 to AV1 in about 5 seconds, moving picture, no black screen), and a stored
value the server does not offer is ignored in favour of the default.

## Saved defaults (the Selkies tab, 1.27.0)

`selkies-defaults.js` + `schema/selkies-defaults.json`. File: `~/.config/edy-rdp/selkies-defaults.json`
(`{"version": 1, "session": {...}, "stream": {...}}`), written through `cockpit.file` as the signed-in user, never as root;
folder 0700, file 0600 (set with `chmod` after the write); `cockpit.file` replaces the file atomically and its tag detects a save
made in between. It holds only the settings named in the schema: no credential, host or token.

**Untrusted on read:** at most 16 KiB; wrong version or not JSON = no defaults and a note on the tab; a bad key or value is dropped and
named; nothing about the file can block Connect. Values that go with a start request (connection, transport, timers, companion) pass the
broker's validation unchanged.

**Precedence on the Session window** (first wins):
1. a value in the URL (links, pop-outs);
2. a choice made during this page visit (including what an application's profile sets);
3. the saved default (only while the window describes a Selkies desktop; switching away gives the earlier value back);
4. the last-used value (browser storage);
5. the built-in default.

A saved default is not written into the URL, so a reload reads the current one. A saved Clipboard default also beats the remembered
per-target choice. Saved timers are sent only when a look at the broker shows no desktop of that mode running.

**Picture and stream settings** travel in the frame's boot message and are stored by the shell (allow-listed names and value forms,
patch `selkies/0029`) under the client's own names before the client is imported. The client sends them with its first SETTINGS message,
so they also apply to a desktop that is already running. They are taken when the page connects: saving does not alter a connected
session, and a reconnect of that page gets the same values. A change in the side panel wins until the frame goes away. The server still
sanitizes every value (with the Fixed rate connection the bitrate range is 1000-50000 kbit/s).

**Not offered, and why:** Session window Resolution / Scale (guacamole client only; Selkies has its own resolution, scaling and HiDPI);
Sound (no effect on a Selkies stream); Streaming engine; congestion control (the Connection profile decides); microphone, webcam,
gamepad, file transfer, sharing, printing, commands, second screen (locked off by the server flags); input and clipboard preferences,
browser cursors, anti-aliasing, side-panel layout and colour scheme (not picture/stream settings); stream mode (the Transport decides);
frame rate "follow the display".

## Known limits

See `todo.md`: the Selkies session does not
appear in the Active Sessions tab yet; file transfer/apps/sharing are deliberately off (audio: private sink, live check pending); mobile browsers,
GPU encoding and many concurrent sessions per host are unproven; the desktop is ephemeral.

## Sound: the Opus codec is shipped and loaded as blob: URLs (1.13.3)

The Selkies client decodes audio in a blob: Worker that `import()`s `codecs/libopus-wasm/index.js` by an absolute URL. The frame CSP allows
only the shell's hash and `blob:` scripts, so that URL was refused and nothing decoded. The package now ships `selkies-web/codecs/libopus-wasm/`
(`index.js`, `libopus.generated.js` with the WebAssembly inline, LICENSE, notices; hash-listed in `selkies-files.json`; the refresh script seeds
them because no client file links to them). `selkies/selkies-shell.js` creates blob: URLs for the codec files first and rewrites the client's
`new URL(`codecs/...`, document.baseURI).href` to the blob: URL. The one CSP addition is `'wasm-unsafe-eval'` in `script-src` (compiling
WebAssembly needs it; it does not allow `eval()`). Check: the frame console says "Audio Decoder Worker decodes on libopus in WASM".
The page's "Click to enable sound and clipboard" banner (pop-outs) also gives the frame the top-level user activation Chrome's autoplay
rule asks for; inside the frame a press or key resumes the client's own AudioContext.

## Fullscreen: scroll lock and mouse capture (1.13.4)

**Scroll lock.** While any element of the plugin is fullscreen (the Guacamole display or the Selkies frame, main page or pop-out, standard or
webkit-prefixed event, or already fullscreen at load) `html` and `body` get the class `fs-noscroll` (`overflow: hidden`), and wheel and
page keys (arrows, PageUp/Down, Home/End, Space, outside form controls) are not allowed to scroll the outer page. A class toggle, so leaving
fullscreen restores exactly what was there.

**Capture mouse (Pointer Lock).** A "Capture mouse" button sits next to each Fullscreen button (main bar, pop-out bar, Selkies bar). Selkies: the
page posts `{selkiesCapture: <nonce>, cmd: "capture"}` to the frame (checked in the frame: sender is the parent, real origin, nonce); the shell
calls `requestPointerLock({unadjustedMovement: true})` (plain `requestPointerLock()` when refused) on the client's `#overlayInput`, the same
element the client's own gaming mode locks, so the client switches to relative motion by itself. This needs `allow-pointer-lock` in the sandbox.
`allow="pointer-lock"` is NOT set: Chromium has no such permissions-policy feature (it logs "Unrecognized feature"); the sandbox token is the
control. Checked in Chromium 2026-12-06 (cptest, branch files served by request interception): a click on the page's button, forwarded by
`postMessage`, DOES satisfy the lock's user-activation rule outside fullscreen. Where the browser refuses (no activation, e.g. fullscreen
without a click), the shell shows an in-frame "Click to capture the mouse" overlay and that click locks. In Selkies fullscreen the page's bar is
covered by the frame in versions before 1.13.5; since 1.13.5 the Fullscreen button fullscreens a wrapper holding the frame and an auto-hiding control strip (below), so the button stays reachable.
Guacamole: `Guacamole.Mouse` only knows absolute positions, so while locked the page adds `movementX/Y` to a clamped virtual position, swallows
the display's `mousemove` and sends that position (button events get the same position); one small block, so Guacamole IS supported.
The toast "Mouse captured for fullscreen app support — press Esc to release the mouse" shows on every lock (page `showToast`, also for
the Selkies path); it says "press and hold Esc" only when the Escape keyboard lock was granted (see below).

**Fullscreen wrapper (1.13.5).** The Selkies Fullscreen button fullscreens `#selkies-fswrap`: the iframe (fills the wrapper) plus
`#selkies-fsbar` with Capture mouse, Exit fullscreen, Disconnect, End session. The strip is hidden above the screen edge except a 6 px hot zone
(a frame swallows mouse events, so the page cannot detect "near the top" otherwise); hover or keyboard focus slides it down; it only displays under
`:fullscreen` of the wrapper. Under pointer lock the mouse cannot reach it: release first (Esc). A pop-out fullscreens the whole page instead
(its menu button stays reachable: it fades out in fullscreen and shows on hover), so there the strip is never shown. Guacamole's Fullscreen button (pop-outs only) also fullscreens the whole page.

**Esc and Keyboard Lock.** Chromium grants `navigator.keyboard.lock(["Escape"])` only to a primary top-level browsing context ("lock() must be
called from a primary top-level browsing context" otherwise). Two cases:
- Main page: Cockpit puts the plugin in an iframe, and the Selkies frame is one inside that. Refused in both, so a plain Esc releases the pointer
  lock at once (the browser's own rule) and press-and-hold is not available. The toast says "press Esc".
- Pop-outs (`#seat`, `#monitor`): `window.open` of the plugin's own URL (`/cockpit/@localhost/guac-rdp/index.html#...`), which cockpit-ws serves as a
  page of its own, not inside the shell: `window.top === window`. In fullscreen with the pointer locked the page takes the Escape lock
  (`kbLockEscape`; `isTopLevelContext`): a short Esc goes to the remote, a press-and-hold leaves fullscreen / releases the mouse, and the toast says
  "press and hold Esc". For a Selkies pop-out the lock belongs to the top document and applies to the tab; checked in headless Chromium that the nested
  sandboxed frame still receives key events and keeps its pointer lock, while its own `keyboard.lock()` is still refused. (CDP-injected keys do not
  go through the browser's own Esc handling, so the browser-level hold/short behaviour itself needs a real browser.)
Since 1.25.0 the page and frame run the Esc ladder (4 s releases the mouse only, 6 s leaves fullscreen, with a floating toast) instead of a single 1.5 s hold, and the browser's own 1.5 s hold pre-empts it in Chromium: see docs/INPUT.md for the audit and what is browser-controlled. (Older text: the 1.5 s Esc-hold timer stays as the backup where the key reaches the page.) The Selkies client's own gaming mode
(Ctrl+Shift+G / X; fullscreen + pointer lock + Keyboard Lock, Esc three times to leave) is unchanged.

**Remote pointer grab.** Selkies has no "pointer grabbed" message. The nearest signal is the server's `cursor,<json>` message: an application that
grabs the pointer normally hides its cursor, and the message then has no image (`curdata` empty) or handle 0. `selkies-shell.js` watches the
text messages it passes to the client; while the page reports fullscreen, a cursor that stays hidden for 250 ms triggers a capture (once per
hidden edge; a manual release is not undone until the cursor has shown and hidden again). If the browser refuses (no gesture) the frame arms the
overlay and the page shows "Click to capture the mouse for this app". It is a heuristic: an application that hides its cursor without grabbing
(a video player) is captured too; Esc releases. No server flag exists for this and none is set. Not verified against a real game on cptest.
Guacamole cannot see remote grabs: only the manual button.


## Keyboard focus after Special keys / Fullscreen (1.20.1)

The Selkies client reads the keyboard inside its sandboxed frame (`#selkies-frame`). The pop-out's Special keys and Fullscreen toggles therefore hand the focus
back to that frame (`focusStream()`), not to the parent's `#display` (a plain div that cannot take focus: the keys stayed on the button). Ctrl+C and Ctrl+V
are plain keystrokes to the session; the REMOTE application does the copy or paste (the browser-clipboard sync is a separate follow-up). Upstream anchors this
relies on: the client's keyboard handlers are on its `window`, `overlayInput` exists once the server sends `MODE websockets`, and the Ctrl+V clipboard hold
(`__selkiesClipReplay`) replays the key when the clipboard read fails.

## Pop-out menu (1.19.0)

The pop-out's control bar (`#seatbar`: Session..., Fullscreen, Capture mouse, special keys, clipboard, Logs, NumLock, Add monitor, the physical-monitor picker)
is the panel of a floating, movable menu button `#seathb` (`hamburger.js`) in every pop-out (`#seat` and `#monitor`, desktop and application). Collapsed it
reserves nothing (`--seatbar-h: 0px`): the display fills the window. Click opens, Esc / click outside / a click into the stream closes; the button is
dragged with pointer events (mouse, pen, touch), clamped to the viewport and re-clamped on resize, remembered per window kind in `localStorage`; a drag is
not a click; events on the button and the panel never reach the session; a mouse press does not take keyboard focus from the stream. All element ids the
other code uses are unchanged. `tests/js/hamburger.test.js`.

## Pop-out stream delays: fewer encoder restarts, quieter console (1.23.0)

Scope: **pop-out windows only** (an application's or the desktop's own window: a top-level Cockpit plugin document hosting the
sandboxed Selkies frame). The page tells the frame in the boot message (`{popout: true, hidePauseAfter: <seconds>}`, built by
`popoutBoot()` in `selkies-ui.js`); without that flag the shell's pop-out adapters do nothing, so the in-page view is unchanged.
Every restart of the encoder shows up as a `PIPELINE_RESETTING` from the server and a blank picture until the next keyframe.

| what | adapter (`docs/UPSTREAM-PATCHES.md`) | effect |
|---|---|---|
| The client "sanitized" its settings and sent them all back about a second after connecting | `selkies/0006` (extended): the shell stores the announced value of every boolean the server marks `locked`/`overridden` in its stand-in storage before the client reads it | no second `SETTINGS,` message, no second reset. The values come from the server's own `server_settings` message, so a flag change in `edy-rdp-selkies-start.sh` needs no edit here |
| The picture blanked and restarted on every hide/show | `selkies/0013` + the session field `hide_pause_after` | the client hears "hidden" only after the pop-out stayed hidden that many seconds; a quick hide/show sends no STOP/START at all |
| `screen-wake-lock` refused ("Could not acquire Wake Lock") | the pop-out frame's `allow=` gets `; screen-wake-lock` (`selkies-ui.js`) | the client's wake lock works. Cockpit sends no `Permissions-Policy` header (measured on 9090, 2026-12-14), so only the iframe delegation was missing |
| `focus-without-user-activation` violation | `selkies/0015` | that policy is an origin-trial feature that cannot be delegated with `allow=` (Chrome: "Origin trial controlled feature not enabled"), so a `focus()` made before any click is parked and done on the first click/key inside the frame |
| `Error detecting initial mode` (CSP refused `/api/status`) | `selkies/0008` (extended): answered locally with `{"current_mode":"websockets","enable_dual_mode":false}` | no network request, no CSP error; matches `--mode=websockets --enable-dual-mode=false` |
| The clipboard Web Worker never started (`error` event on the module worker) | `selkies/0014`: the inline worker source starts as a classic blob worker | the worker runs (the client no longer falls back to the page). The clipboard synchronisation itself is a separate follow-up |
| 9-13 `Failed to execute 'postMessage' ... ('null')` | `selkies/0015` | the client's refused self-posts are dropped before the browser logs them (same outcome, no error) |

### Session field `hide_pause_after`

`schema/session-types.json` (`properties.hide_pause_after`, `x-fields.hide_pause_after`, element `opt-hidepause` in `index.html`; the
Applications editor and `schema/app-profile.json` carry it as `session.hide_pause_after`). Values in seconds: `10` (default), `5`, `30`,
`60`, `300`, `0` = pause at once (Selkies' own behaviour), `-1` = never pause. Visible only for the Isolated desktop with Selkies; it is
carried into a pop-out through the URL control `hp=` like the other Session fields. Only the hidden half is delayed: the **show** always
reaches the client (it re-acquires the wake lock and asks for a keyframe), and when nothing was paused it sends no `START_VIDEO`.

### Measuring it: `tests/selkies-popout/harness.js`

A manual end-to-end (not in `run_tests.sh`): serves `selkies-web/` with the package CSP, loads it in a sandboxed frame and bridges the
frame's WebSocket to a REAL Selkies server over its unix socket, so the client's outgoing messages and the server's answers are counted
unmodified. Each scenario runs "before" (no pop-out flag = 1.22.1 behaviour) and "after".
`PW_MODULE=<playwright> node tests/selkies-popout/harness.js --sock <selkies.sock> --pw <basic-auth password> [--repeat 5] [--only connect|quick-hide-show|long-hide-show|clipboard|probes|clip-roundtrip|clip-off|clip-denied|clip-pending] [--display :N] [--out DIR]`.
The server can be a throwaway `selkies session --host --session "sleep 3000" ...` with the flags of `edy-rdp-selkies-start.sh` on a socket under a scratch directory.
Limits: visibility is simulated (`document.hidden` + a `visibilitychange` event in the frame; a headless page cannot be hidden), headless Chromium
refuses a real wake lock ("permission request denied") although the policy now allows it, and the harness serves plain http, not Cockpit.

## Decoder watchdog and fallback (1.27.1)

The client gives up on a decoder that puts out nothing while chunks arrive: after 4 to 8 s it retries in software, 7 s later it lets the
browser choose again, and 7 s after that (22 s in all) it closes the stream and reloads its frame on a safer encoder.

**Which browsers depend on `selkies/0030`.** The frame reads the stream on the page (`socket_worker=false`, the only socket the shim can
stand in for). Chromium decodes on the page too. Firefox decodes in the client's video worker, and there the client learns of outputs only
from a report the worker sends when it reads the socket itself, so without the adapter every Firefox session was torn down 22 s after each
attach although video was being decoded. The adapter adds that report (at most one a second).

**What a window remembers (`selkies/0031`).** After an encoder fallback the frame tells the page, over its port, the encoder now used, the
one that failed, whether it was a crash or a missing decoder, and the crash count. The page (`selkies-client.js`,
`createFallbackMemory`) checks each field against fixed words and hands them to the next frame, which starts on the working encoder even
when a saved default names the failed one. Nothing is written to disk; a new window starts from the saved defaults. A minute of healthy
picture clears the count. The status line names the encoder and the reason once.

**H.265 in Firefox on Linux.** Firefox there has no H.265 WebCodecs decoder, so a saved `h265enc` is switched to H.264 at the start of the
first frame (the status line says so) and later frames of the window start on H.264. Saving H.264 as the default avoids the switch.

**Reproducing.** `tests/selkies-firefox/server.sh DIR` runs a private Selkies (application session, unix socket only) and
`tests/selkies-firefox/harness.js --sock DIR/s.sock --profile ~/snap/firefox/common/NAME` drives a headless Firefox over WebDriver BiDi
with no dependencies, printing how long each attach lived, the longest gap without a frame and the console lines of the frame.

## Poor connection, rate cuts and the Connection profile (1.25.5)

Selkies' own **congestion control** (`--congestion-control`, default on) steers the video rate of a WebSocket display. It reads the queue a
display's frame round trip shows past the path's own and its jitter, and the frames the page reports lost or left out. When it decides the path
is short it sends the page `CC_RATE <kbps>` and `CONNECTION poor` (the client's "Poor connection" banner) and cuts the encoder's rate. The
server log (`journalctl --user -u edy-rdp-selkies`) names each cut: `Congestion control[primary]: video bitrate 8000 -> 471 kbps (round trip 5 ms
over a 5 ms floor, 863 kbps delivered ...)`. A round trip at its floor with a low "delivered" figure is a stall or loss burst (typically Wi-Fi: a
TCP connection in retransmit with `cwnd` 1-2), not a queue.

**A cut rate is remembered per page for a day.** Selkies keeps the rate a page's display held for 10 s and starts that page's next stream
there, "for a day or until the user sets a bitrate": a bad minute on Wi-Fi can leave the next sessions starting low. **Setting a bitrate in the
sidebar (Video Settings) resets it.** A restarted server starts the page at the remembered rate too.

### Session field `connection`

`schema/session-types.json` (`properties.connection`, `x-fields.connection`, element `opt-connection` in `index.html`, URL control `cn=`).
Visible only for the Isolated desktop with Selkies. Values:

| Value | Selkies flags added | Use |
|---|---|---|
| `adaptive` (default) | none: today's behaviour | the internet, a shared or narrow link |
| `lan` | `--congestion-control=false --video-bitrate=12000,1000-50000` | wired or good Wi-Fi, where the cuts and the banner are false alarms |

`--congestion-control=false` "holds the chosen bitrate whatever the path carries, so a path slower than it lags or drops frames" (Selkies `--help`).
`--video-bitrate` is `initial,min-max` in kbps: 12 Mbit/s to begin with (above the 8 Mbit/s the same Wi-Fi was seen to carry, so full-screen
motion is not starved, yet far below a gigabit LAN) and a sidebar range of 1 to 50 Mbit/s so a slider slip cannot ask for 1 Gbit/s over Wi-Fi.
Selkies' own back-pressure (a client more than a few frames behind has frames skipped) still protects a slow link; only the rate steering is off.

The profile is applied **when the desktop starts**: the page sends `connection` with the `start` request, the root broker allow-lists it
(`adaptive` or `lan`, anything else is `invalid / bad-connection`), hands it to `edy-rdp-selkies-start prepare <uid> <connection>` (validated again,
written to the root-owned `<uid>.env`), and `run` maps it to the fixed flag list above. No page value ever reaches a command line. A desktop that
is already running keeps the profile it started with until it is ended (**End session**) and started again. Applications (`run-app`) are not
changed in 1.25.5 and always run adaptive.

## Pop-out clipboard (1.24.0)

Scope: **pop-out windows only** (the in-page view has no clipboard bridge). Text both ways between the browser and the Selkies session.

**Why a bridge.** The client runs in a sandboxed opaque-origin frame; the browser gives such a frame no usable `navigator.clipboard`, and the client's own
engine (reads on focus/paste, writes on a remote copy) failed there. The pop-out's top document is the Cockpit origin and can be granted clipboard access,
so it does the I/O and the frame's shell (`selkies/selkies-shell.js`, patch `selkies/0016`) moves text over the one MessagePort the frame already has. In a
pop-out the shell hides `navigator.clipboard` from the client, so its own engine stays quiet (the frame's `allow=` still lists the clipboard; it no longer matters).

| direction | trigger | path |
|---|---|---|
| session -> browser | the session's X clipboard changes (the server pushes `clipboard,<b64>`, or `clipboard_start,<mime>,<n>` / `clipboard_data,<b64>`... / `clipboard_finish`; texts of 512+ characters arrive as a gzip binary frame, byte `5` + gzip) | shell reassembles `text/plain` -> `{t:"clip-out"}` -> `createClipboardSync.out()` -> `writeText` while the pop-out is focused; else pending until the window's `focus` or a click/key in the frame (`{t:"clip-gesture"}`) |
| browser -> session | Ctrl/Cmd+V or Shift+Insert in the frame (prefetch on the Ctrl/Meta key and on window focus) | shell holds the key (and the events behind it), `{t:"clip-need",seq}` -> page `readText` -> `{t:"clip-set"}` -> `cw,<b64>` (`cws/cwd/cwe` chunks from 192 KiB) + `cr`; `clipboard_reply,cr` or 150 ms acknowledges; the held keys are replayed as copies flagged `__selkiesClipReplay` (the flag the client's own paste hold ignores). Hold ends at 450 ms at the latest (a permission prompt must not freeze the keyboard) |

- **Setting.** The session's Clipboard checkbox (`#opt-clipboard`, URL `clip=1`, Applications editor `clipboard`) switches the whole bridge (`env.clipboardOn()`); un-ticking it while connected is live (`{t:"clip-state"}` to the frame). Off: nothing is read, written or sent. The server runs with `--enable-clipboard=true` regardless (`edy-rdp-selkies-start.sh`).
- **Hamburger status** (`#selkies-clip-status` in `#seatbar`): `on`, `off`, `permission denied` (Chrome refused `readText` for the Cockpit origin: allow clipboard access in the site settings, then click the window; shown with one toast), `not available` (no `navigator.clipboard`, e.g. an insecure origin).
- **Limits.** Text only (an image copied in the session stays in the session; `clipboard_binary` is untouched), 1 MiB per direction in bytes (more is dropped, not truncated), no echo (the session repeats its clipboard after each `cr`; the same text within 3 s is not written again, the same local text is not sent twice). A write needs the pop-out focused (Chrome) or a gesture (Firefox): until then the newest remote text waits and wins on focus. The remote clipboard is replaced by the browser's when the browser's text changed and a paste intent or window focus follows.
- **Never logged.** No code of the bridge logs, traces or reports clipboard contents, only the state word (a unit test fails on a log call in the three sources). The only server-visible record is the session's own.
- **Proof.** `tests/selkies-popout/harness.js` scenarios `clip-roundtrip`, `clip-off`, `clip-denied`, `clip-pending` (the frame's `allow=` has no clipboard, so only the page's I/O can pass), helper `tests/selkies-popout/xclip_gtk.py` (needs python3-gi: it owns / reads the X clipboard of the session's display; `GDK_BACKEND=x11`, `DISPLAY`/`SELKIES_DISPLAY`, `XAUTHORITY`); unit tests `tests/js/selkies_clipboard.test.js`.


## WebRTC transport: the UDP forwarder and the host-only address (1.26.0)

Selkies can stream over WebRTC instead of its WebSocket (media, audio and input then travel as UDP between the browser and Selkies; only the
signalling uses the WebSocket). The transport is opt-in, for clients that open Cockpit **directly** on the host (the LAN address, the
WireGuard address, the tailnet address); behind a front door only the WebSocket is offered. 1.26.0 ships the host side; the Session field
that uses it arrived in 1.26.1 (next section). Nothing here runs unless `./deploy.sh --with-webrtc` enabled it.

```
browser --UDP--> 192.168.2.14:349xx --edy-rdp-webrtc-fwd (unprivileged)--> 10.251.79.1:349xx (edywrtc0) = Selkies' only ICE address
```

* **Why a forwarder.** Selkies is a user unit (it cannot join a network namespace) and binds every address it is not told to ignore. It is
  given ONE host-only address on a dummy interface, `edywrtc0` = `10.251.79.1/32`, and told to ignore every other interface. The forwarder
  listens on the address the browser used and relays to it. The public port and the Selkies mux port are the same number, one per desktop,
  `34900-34963` (64 desktops; the forwarder honours 16 at a time).
* **What may open a flow** (`webrtc/edy_rdp_webrtc.py`, `webrtc/edy_rdp_webrtc_fwd.py`): a datagram from a source with no flow is dropped
  silently unless it is a strictly parsed STUN Binding request whose USERNAME names an ICE ufrag registered for that port, whose
  MESSAGE-INTEGRITY verifies with that session's ICE password, from the one client IP registered for the port, with a transaction id not
  already seen from another source. Then the source address:port is mapped; a client that moves must pass the check again. Nothing is
  ever sent to an unverified source (no reflection, no amplification). Flows, sessions and unverified datagrams are bounded.
* **Who registers.** Only the root broker, over `/run/edy-rdp-webrtc/ctl.sock` (0600; `SO_PEERCRED` uid 0 is checked as well). The ufrag and
  password come from the SDP the broker itself relays; the port is the one the broker gave the session; the target is a constant. A user
  cannot name any of them. ICE passwords are in memory only.
* **The nft guard** (`hardening/edy-rdp-webrtc.nft`, table `inet edy_rdp_webrtc`): UDP 34900-34963 is dropped unless it is forwarder to Selkies
  over `lo` (10.251.79.1 to 10.251.79.1) or addressed to a listed forwarder address; and an output-hook rule lets only the forwarder's static account
  `edy-rdp-webrtc` send to 10.251.79.1 in the range (a local user cannot bind that address and write straight to someone's Selkies). It closes the range even if Selkies binds an interface
  it was meant to ignore or one that appeared after it started, and it is closed with an empty address list or a failed load (the loader
  puts the set and the table in one transaction). It drops only this range and accepts nothing outside it.
* **The interface and the guard** are created by `edy-rdp-webrtc-net.service` (`webrtc/edy-rdp-webrtc-net.sh start|reload|stop|status`);
  the forwarder unit (`edy-rdp-webrtc-fwd.service`) requires it.
* **Configuration** (`.env`): `EDY_RDP_WEBRTC_LISTEN_ADDRS` (this host's own addresses, comma-separated; empty = off) and
  `EDY_RDP_WEBRTC_CLIENT_NETS` (outer bound for client addresses; private ranges and 100.64.0.0/10 only). After a change:
  `systemctl reload edy-rdp-webrtc-net.service && systemctl restart edy-rdp-webrtc-fwd.service`.
* **Conflicts checked on edt1 (2026-12-28).** `10.251.79.0/24` is unused (no route, no address, no config mentions it). UDP 35000-35006
  were already taken by other processes, which is why the range is 34900-34963 (inside the reservation the sysctl drop-in already holds,
  where no UDP socket was bound). `ufw` is inactive and `iptables -S INPUT` is `ACCEPT`, so no host rule has to be added to let the
  datagrams in; if a host does filter input, allow UDP 34900-34963 to the listed addresses.
* **Test it** without touching the host: `python3 -m unittest tests/webrtc_test.py` and `bash tests/webrtc_nft_test.sh` (private
  network namespace; real `ip` and `nft` there).

### Forwarder budgets and what remains (1.26.0 review, 1.26.2)
A datagram from any source IP but the registered client's is dropped first and costs nothing. What claims the client's IP has its MESSAGE-INTEGRITY
**verified before any budget is charged**, so forged packets can never use up what a genuine check needs, not even from the client's own address:port.
A failure is only counted and dropped; past its budget (20/s, burst 40 per source address:port, and 1000/s per port over unmapped sources) it is
counted as `drop_ratelimit`. Verified STUN on a known flow has its own limit (200/s, burst 400: a captured check sent over and over), and non-STUN
traffic keeps the 4000/s flood guard. A success response names no key, so while a source is over its failure budget only the flow's last good client
password and the newest one are tried. **Cost and what remains:** verification is one parse and one HMAC per datagram on one thread. Measured on
loopback (46-thread host) with forged checks from the flow's own address:port: about 11 % of one core at 5,000/s and 50 to 65 % at 30,000/s (the
receive path alone accounts for most of it), with every genuine check answered. A larger flood than one core can receive drops datagrams in the
socket buffer, genuine ones included. A full flow table evicts the oldest flow quiet for 2 s instead of refusing the newcomer.

**Replay.** The transaction id of EVERY verified check is remembered per session, not only the one that opened a flow, in a 256 KiB salted Bloom
filter (4 MiB for all 16 sessions). It never forgets while the registration's port lives, so a captured check cannot open a flow from another
source port; a retransmission from the same source, a client that moved (its new check has a new id) and a reconnect are unaffected. A false
positive (about 0.3 % after a day at one check a second) refuses one check as a flow opener, and the browser's next one succeeds. The memory is the
forwarder's: after the forwarder restarts, or the port is released, it starts empty.

### The relay filters by metadata before Selkies sees anything (1.26.0 owner requirement)
Every datagram the forwarder receives meets these checks in this order, cheapest first; each drop has its own counter in `status` (`edy-rdp-webrtc-fwd` control op, per
port, no password, no ufrag, no client address) and **no dropped datagram is ever answered**:
1. **the port has a live registration** (`drop_no_registration`);
2. **the source IP is the registered client** (`drop_wrong_client`): costs nothing, spends no budget, and every rate limit below comes after it;
3. **a known flow** (source IP and port): the first byte must be a WebRTC class (RFC 7983: STUN 0-3, DTLS 20-63, RTP/RTCP 128-191) with the class's minimum length and at
   most 2048 bytes (`drop_not_webrtc`: ZRTP, TURN channel data, QUIC and anything else; `drop_bad_length`; `drop_oversize`); a per-source flood guard (4000/s) applies to
   everything but STUN;
4. **STUN on a known flow** must be a well-formed Binding request with this session's ufrag and a valid MESSAGE-INTEGRITY (the browser's ICE and consent checks), verified like
   the first one, verified first and limited after (`drops{<reason>}`: `bad-mi`, `unknown-ufrag`, ...). Any other STUN class (responses, errors, indications) is dropped and
   counted by type only (`drop_stun_class`, `stun_other{"0x0101": n}`; 8 types by name per port, the rest as `other`). **Measured against a live session: Selkies does send checks of its own, and the browser answers each with a
   Binding success response (0x0101) that has no USERNAME and is signed with the browser's OWN ice-pwd; dropping those killed the connection after ~40 s.** They are therefore
   handled: the broker relays the browser's SDP answer, takes its ice-pwd and registers it with the forwarder (`cpwd`), and a response on a known flow must carry a valid
   MESSAGE-INTEGRITY keyed with it (`drops{response-bad-mi}` otherwise; with no client password known they are counted as `drop_stun_class`);
5. **an unknown flow** is opened only by a valid signed Binding request (replay check, flow cap with eviction; failures have a per-source budget).
Only what passes reaches Selkies.

### Accepted risk: other local accounts (owner decision)
Spoofing or bypass of the relay by another local account on the host is **not** a design goal. A local account can send to `10.251.79.1` directly; Selkies' own ICE and DTLS
checks still apply to what it sends. The output-hook rule (only the forwarder's account may send to `10.251.79.1` in the range), the mux-socket ownership check and the skipping of
ports a user already holds were finished and tested before this decision and are kept as defence in depth, not as a boundary to rely on. Traffic from the network is held
to the nft rules and the relay's checks above. A failed bind of the mux port (it can happen by accident) is refused visibly: audit `reason=mux-unbound|mux-owner`, and the page offers WebSocket.
## WebRTC transport: the Session field, who may use it, the fallback and what does not work (1.26.1)

Session window, Streaming = Selkies, field **Transport**: `WebSocket (through Cockpit)` (the default, exactly as before) or `WebRTC (UDP, direct
LAN or VPN)`; URL control `tr=websocket|webrtc`; schema `transport` in `schema/session-types.json`, allow-listed by the page, the broker
(`TRANSPORTS`) and the start helper. Like `connection` (the Connection profile) it applies **when the desktop starts**: a running desktop keeps
the transport it started with (the start reply says which, and `transport_wanted` when it differs). The Connection profile and the Transport are
independent: `lan` (fixed rate, `--congestion-control=false --video-bitrate=12000,1000-50000`) was run together with WebRTC and Selkies took both.
Desktops only: an application started alone is always WebSocket.

### When WebRTC is offered, and who decides
The broker decides, never the page (`selkies/edy_rdp_webrtc_plan.py`). The option is disabled with the reason written under it unless:
1. `EDY_RDP_WEBRTC_LISTEN_ADDRS` is set and the forwarder runs (else "not-configured" / "forwarder-down");
2. the page was opened on **one of those addresses as an IPv4 literal** (`https://192.168.2.14:9090`). The page sends `location.hostname` as a
   hint only when it is such a literal; any name (`edt1.os1.skarke.net`, a front-door name) makes the transport unavailable ("not-direct"). The hint
   can only switch the transport OFF; it never chooses an address;
3. the caller's own Cockpit login session is found from the pid the kernel reports for the broker connection (`SO_PEERCRED`, then
   `/proc/<pid>/cgroup` `session-N.scope`, then `loginctl show-session N`): its `User` is the caller, `Service=cockpit`, `Remote=yes`,
   `Class=user`, state active/online, and its `RemoteHost` is an IPv4 address inside `EDY_RDP_WEBRTC_CLIENT_NETS` (private ranges and
   100.64.0.0/10 only), not a configured proxy (`EDY_RDP_WEBRTC_PROXY_IPS`) and not this host;
4. the forwarder, asked `route`, says the kernel answers that client from the page's address (a UDP `connect()` sends nothing). That is the
   **listen address**; it must be one of the configured ones and equal the page's hint ("route-mismatch" otherwise).

**How the client is restricted.** The client address is the `RemoteHost` of the Cockpit login (logind). It is registered with the forwarder for
the session's port, and the forwarder drops every datagram from any other source IP before it parses it. Cockpit and logind report the TCP peer
of the login, so a client whose UDP leaves from another address than its TCP (split-tunnel VPN, a second interface) will not connect: the fallback
below says so. Behind a front door the login's RemoteHost is the proxy or the real client and the page's address is a name, so the transport is
unavailable (a later stage can add a front-door route).

### What the broker does
`start` (transport webrtc, desktop not running): plan, take the lowest free port of 34900-34963, hand `prepare <uid> <connection> webrtc <port>
<listen>` to the start helper (validated again there), which writes `<uid>.env` (transport, port, address) and `<uid>.rtc.json` (an ICE
configuration with **no** server) and `run` starts Selkies as
`--mode=webrtc --enable-dual-mode=true --webrtc-udp-mux-port=PORT --webrtc-ice-lite --webrtc-public-ip=LISTEN --webrtc-ignore-interfaces=<every
interface except edywrtc0> --rtc-config-json=FILE --stun-host=10.251.79.1 --stun-port=3478`. The encoder list is the 1.25.6 one without `jpeg`
(WebSocket-only), so H.264 stays first and the default (verified: the stream is `video/H264`).
`attach` takes the signalling path `/api/webrtc/signaling/` for a WebRTC desktop and `/api/websockets` for a WebSocket one, each refused on the other.
When Selkies' offer (an SDP) passes through the relay, its ICE ufrag and password are registered with the forwarder **before** the frame reaches the
browser, after the caller, client address and listen address are checked again; a refusal closes the stream (audit line `event=webrtc result=refused
reason=...`, never the password or an address). A desktop that ends tells the forwarder to forget its port; a desktop started before a broker
restart is adopted from its `<uid>.env`, which is the single source of truth.

**Renewal and restarts.** A registration lives one hour and the broker renews it at a third of that while the session lives; a registration the
forwarder lost (it restarted) is made again from the ICE credentials the broker keeps in memory. Those credentials are never written to disk, so
**after a broker restart** an adopted desktop is renewed by its port alone (the forwarder still has the credentials and the client address). If the
forwarder lost it as well (both restarted, or the broker was down until it expired), media stops until the page reconnects (**Connect**, or a reload
of the desktop window): the new signalling stream carries a new offer, which registers the desktop again. Nothing in the desktop is closed.

### If WebRTC does not connect: the fallback, and nothing is killed
The sandboxed frame reports its connection state (shell adapter `selkies/0027`). The page waits 8 s from the signalling stream opening; on "failed", on
no connection in time, on two closed set-ups, or on a connection lost for 10 s it says plainly (text in the schema, `x-rtc`): *WebRTC did not connect
within 8 seconds (UDP between this browser and the host may be blocked, or this browser reaches the host from another address than the one Cockpit saw).
Your desktop and everything running in it is still there and nothing has been closed.* with the button **Use WebSocket instead**. The button asks the
broker `switch-transport`, which POSTs `{"mode":"websockets"}` to `/api/switch` on the desktop's own socket (Selkies dual mode, started with
`--enable-dual-mode=true`): the desktop, its login session and its applications are untouched, only the stream is renegotiated (tested: the PIDs
of the applications running in the desktop were the same before and after). If the switch fails the page says so and offers, behind an explicit
confirmation dialog that names the loss of unsaved work, to end the desktop and start it again over WebSocket; nothing ends the desktop on its own.

### `webrtc 'block'`: tested, and not honoured
Chromium 151 (the Playwright build) did not honour the `webrtc 'block'` CSP directive in the sandboxed frame (a page served with it still gathered
ICE candidates), so it is **not** added to the package CSP, and connect-src does not govern WebRTC either. The shell therefore does what it can
(adapter `selkies/0027`, defence in depth, not a boundary against hostile code in the frame): in a WebSocket desktop `RTCPeerConnection` throws; in a
WebRTC desktop the connection is made with no ICE server and a never-relay policy whatever the client asks (tested in the browser: the configuration
that reached the engine was `iceServers: []`), `/api/turn` is answered locally, and the server is started with a configuration file without servers
and a dead STUN host, so no third party is ever offered or contacted. **Remaining risk (accepted, documented):** the Selkies client is third-party
code in an opaque-origin frame; a WebRTC-capable frame has a UDP path to any address its network allows (LAN hosts, for example) because the CSP
cannot close it, in WebSocket sessions too (script that bypasses the shell's wrapper, for example through a child frame). The host-side guard
(`hardening/edy-rdp-webrtc.nft`) protects the host's Selkies sockets, not the user's browser network.

### Known gaps and what was measured (WebRTC)
* **Clipboard works over WebRTC, both directions, through the same safeguards as the 0016 bridge (since the 1.26.1 review).** The session speaks JSON on its data
  channel (`clipboard-msg`, or `-start`/`-data`/`-end` for large text, gzipped as a bare gzip stream when 512 characters or more); the shell maps each message to the
  WebSocket text the one assembler already understands (so the 1 MiB cap and the text/plain-only rule are the same), and sends `cw`/`cws`/`cwd`/`cwe`/`cr` over the data
  channel (never over the signalling WebSocket). The Session's Clipboard setting gates both directions in the frame and in the page, nothing is ever logged, images are not
  forwarded. Measured end to end: a short text with non-ASCII characters and 247,500 characters from the desktop reached the browser's clipboard; text written in the
  browser and pasted with Ctrl+V reached the desktop's CLIPBOARD; with the setting switched off a later copy in the desktop did not reach the browser.
* **Audio works over WebRTC.** With a test tone in the desktop's private sink the browser's `inbound-rtp` audio received 148 KB in 3 s with `audioLevel` 0.126 and rising
  `totalAudioEnergy`; the audio track arrives in the same stream as the video (the client attaches that one element), so the page's Mute sets `muted` on it and Unmute clears it
  (measured on the element; the loudspeaker itself was not listened to). An audio/video element created or played after Mute is muted at once (media tracker, tested).
* **Hide-pause** (`hide_pause_after`) is a WebSocket feature (the client sends `STOP_VIDEO`); a hidden WebRTC window keeps streaming (measured: frames continued while hidden)
  and the browser's own background throttling applies.
* **The no-input timer does not apply to a WebRTC desktop.** The broker cannot see input that travels as encrypted UDP, so it cannot tell a desktop in use from an idle one;
  ending one on a blind guess would lose work. The Session window says so under Transport; the disconnected timer (a signalling stream is attached while the page is
  there) and the maximum lifetime still apply.
* Cursor shape, the Special keys menu and sidebar file actions were not exercised separately; keyboard, mouse, screen resize and pointer capture were. The Esc hold ladder
  (4 s release of the captured mouse) was not exercised: headless Chromium does not run the browser's Esc handling, so the same step does not release the lock over WebSocket either.
* App-ended close: applications are WebSocket-only, so the pop-out close path is unchanged.
* The logind lookup (`client_of`) was tested with a faked `loginctl` and `/proc` and, in the production broker sandbox, against a real session of a throwaway user (it runs and
  answers "no Cockpit session" for a non-Cockpit one); a real direct Cockpit login was **not** used.

### Registrations stay alive; addresses are re-read (1.26.1 review)
The broker registers a session's ICE credentials with a lifetime (`wr_ttl`, 3600 s) and, while the session lives, renews it at a third of that and checks every 10 s that
the forwarder still knows the port: after a forwarder restart it registers again from the credentials it keeps **in memory** (the browser's next ICE check, repeated every few
seconds, opens a flow again). A port is reusable only after the forwarder has answered its release, a stale registration of a port is replaced rather than refused, and at start
the broker releases registrations of desktops it no longer has. A broker restart loses the in-memory credentials: the registration is then only kept alive (`renew`) until the
next page connect registers afresh. The listen addresses, client networks and proxies are re-read from the `.env` (`EDY_RDP_ENV_FILE`) at every plan, so changing
`EDY_RDP_WEBRTC_LISTEN_ADDRS` needs `systemctl reload edy-rdp-webrtc-net.service && systemctl restart edy-rdp-webrtc-fwd.service` and **no** broker restart (which would cut
every Selkies stream); an invalid value switches the transport off. The mux port on the host-only address must belong to the desktop's own Selkies (read from
`/proc/net/udp` before every registration): a port a local user already holds is never handed out, a socket that outlives a switch to WebSocket quarantines its port, and a
desktop whose Selkies could not bind the port is refused visibly (audit `reason=mux-owner|mux-unbound`, the page offers WebSocket).

### What a deploy creates (WebRTC)
Interface `edywrtc0` (dummy, `10.251.79.1/32`, IPv6 off); nft table `inet edy_rdp_webrtc` (input hook, policy accept; the four rules for UDP
34900-34963 above, set `fwd_addrs` filled from `EDY_RDP_WEBRTC_LISTEN_ADDRS`); units `edy-rdp-webrtc-net.service` and `edy-rdp-webrtc-fwd.service`
(`DynamicUser`, `/run/edy-rdp-webrtc/ctl.sock` 0600); UDP listeners on the listed host addresses in 34900-34963, one per WebRTC desktop, opened on
demand. `./deploy.sh --with-webrtc` and the `.env` key are the switch; nothing else changes on a host that does not use them.
