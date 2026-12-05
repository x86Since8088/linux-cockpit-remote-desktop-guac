# Selkies streaming (optional)

The Session modal's **Streaming** field chooses how the **Isolated** desktop reaches your browser:
**Guacamole (default)** or **Selkies**. Selkies is installed only by `deploy.sh --with-selkies`; on a host
without it the field does not appear and nothing here runs.

## What it is, and what it is not

- A *separate, lightweight private desktop* per user: an Xvfb display with CPU (x264) encoding and either
  Selkies' own desktop shell (panel, taskbar, file manager) or one application, streamed to the browser over a
  single WebSocket. It is **not** your GNOME session and **not** the Isolated GNOME desktop that Guacamole
  shows. GNOME/KDE under Selkies would need Wayland and xdg-desktop-portal and is out of scope.
- **Isolated only.** The other scenarios (Virtual monitor, Console, Login screen, Wayland VNC, Remote RDP/VNC)
  stay Guacamole-only. For them the field is shown disabled with the reason "Selkies is only offered for the
  Isolated desktop; this session uses Guacamole."
- Software encoding only (no GPU/NVENC), WebSocket mode only (never WebRTC or dual mode: no UDP, no TURN, no
  ICE), no audio in v1.
- Third-party code: Selkies is MPL-2.0 (https://github.com/selkies-project/selkies). The plugin pins release
  **2.3.0**.

## Data path

```
browser page (guac-rdp)            Cockpit HTTPS            root broker               Selkies (as the user)
 selkies-client.js  ──stream channel──▶ cockpit-bridge ──▶ /run/edy-rdp/selkies.sock ──▶ /run/edy-rdp-selkies/<uid>/selkies.sock
   key in memory only   (the page's own Cockpit connection)  SO_PEERCRED, HMAC key store    UNIX socket, basic auth injected by the broker
 iframe guac-rdp-selkies (Selkies web client + selkies-shim.js) asks the page to open the stream; it never sees the key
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
| revocation | keys, handles and streams are dropped when the session ends (explicit End session, unit stopped or restarted, idle for `EDY_RDP_SELKIES_IDLE_TTL`) and the keys and streams of a bridge are dropped when that bridge process exits |
| upstream | the broker connects to the user's Selkies socket and injects HTTP basic auth read from a per-start random password file; that password never reaches the browser |
| audit | `AUDIT event=... uid=... result=...` lines (issue, renew, attach, detach, start, stop, session-end, lockout, bridge-exit) with only a uid, a **public handle**, a bridge pid and fixed words; never a key, handle or password |
| handles | session ids/handles are stored only as an HMAC. The admin surface (`list`, `stop`) speaks *public handles* (a different HMAC), never the secret handle |

The upstream password file `/run/edy-rdp-selkies-secret/<uid>.pw` is owned by **root**, group = the user's
primary group, mode 0440, in a root-owned directory: Selkies (the user) can read it, the broker (root) can read
it, and the user can neither replace it nor point it at another file. The broker opens it with `O_NOFOLLOW` and
checks owner and mode on every attach.

## The per-session unit

`edy-rdp-selkies@<uid>.service` (template, started and stopped only by the broker, never enabled):
`User=<uid>`, `UMask=0077`, `RuntimeDirectory=edy-rdp-selkies/<uid>` mode 0700 (the socket lives there), no TCP or
UDP port, `NoNewPrivileges`, `PrivateTmp`, `ProtectSystem=full`, `RestrictAddressFamilies`, `CPUQuota`/`MemoryMax`
from `.env` (applied by the broker with `systemctl set-property --runtime` at start, with the same defaults baked
into the unit). The desktop is **ephemeral**: it lives in the unit; its files are the user's own in their home.

Selkies is started as `selkies session --mode=websockets --use-cpu=true --encoder=h264enc --unix-socket=...`.
Flags turned **off** for v1 (explicit on the command line so a changed upstream default cannot turn one back on):

| flag | why |
|---|---|
| `--mode=websockets --enable-dual-mode=false` | WebSocket over Cockpit's HTTPS only; no WebRTC, no UDP, no ICE/TURN, no mode switch in the UI |
| `--audio-enabled=false --microphone-enabled=false` | no audio in v1 (smaller surface; Pulse is not exposed) |
| `--webcam-enabled=false` | no camera uplink |
| `--gamepad-enabled=false --uinput-gamepad=false --publish-input-devices=false` | no gamepads, no `/dev/uinput`, no evdev mirroring |
| `--printing-enabled=false` | no CUPS print queue handed to the browser |
| `--file-transfers=none` | no upload/download (would need the `/api/*` fetch shim too) |
| `--command-enabled=false` | no command messages (off by default upstream; explicit) |
| `--enable-sharing=false --enable-collab=false --enable-shared=false --enable-player2/3/4=false` | one controller only: no share links, no viewers, no collaborators |
| `--second-screen=false` | single display |
| `--pelorus=false` | the built-in AI desktop agent API is off |
| `--enable-metrics-http=false` | no metrics endpoint |
| `--ui-show-sidebar=false --ui-show-core-buttons=false --ui-show-logo=false` and `--ui-sidebar-show-{files,apps,sharing,gamepads,webcam,audio-settings}=false` | the Selkies chrome is hidden; the guac-rdp toolbar (Fullscreen, Disconnect, End session, key status) replaces it. The *Apps* panel would also fetch a remote catalog |

Left on: `--enable-resize=true` (the remote screen follows the browser window) and `--enable-clipboard=true`
(both directions, browser permission prompts apply). `--basic-auth` is on with the per-start password.

## The plugin side

- `selkies-client.js` — broker client (start, issue, renew timer at half TTL, re-issue, stream open, release/end,
  pagehide cleanup). Pure logic, unit-tested in node.
- `selkies-ui.js` — the Streaming field, the toolbar, iframe, reconnect with backoff (3 s grace for the client's
  own reconnect, then reload with 1-2-4-8-16-30 s delays, 6 tries), Dependencies-tab rows.
- `selkies-web/` — a **second Cockpit package** (`/usr/share/cockpit/guac-rdp-selkies`): the Selkies 2.3.0 web
  client, mirrored unmodified except one `<script>` tag in `index.html`, plus `selkies-shim.js` which replaces
  `window.WebSocket` for the client's one URL (`/api/websockets`). It is a separate package because the client
  needs `unsafe-eval` and `blob:` in its Content-Security-Policy and Cockpit sets CSP per package: **the guac-rdp
  page keeps Cockpit's default CSP**; only the iframe package is relaxed (and only it; `frame-ancestors 'self'`).
- **Version match.** `selkies-web/VERSION` must equal the installed server version and the plugin's pinned
  release. The broker's `probe` checks all three; on a mismatch the field is shown disabled with the reason, and
  the Dependencies tab shows the versions. Never copy a client from one Selkies release to a server of another.
- Refreshing the client when the pin moves: `selkies/edy-rdp-selkies-client-refresh.py --out selkies-web` (as an
  unprivileged user, on a host with the new Selkies), then bump `PINNED_VERSION` in the broker and the hashes in
  `deploy.sh`.

## Install

```
sudo ./deploy.sh --with-users --with-selkies
```

Downloads the `.deb` (amd64/arm64) or `.rpm` (x86_64/aarch64) of release 2.3.0 from
`github.com/selkies-project/selkies/releases/download/2.3.0/`, verifies its **hard-coded SHA-256** (a mismatch
refuses and installs nothing), installs it, and enables `edy-rdp-selkies.socket`. `--selkies-pkg FILE` uses a
local copy, still verified against the same pin. No pip. Without the flag nothing changes: the broker, unit files
and client are placed on every install (so a later `--with-selkies` needs no re-deploy) but nothing is enabled.
Users must be in group `cockpit-guac-rdp`, like the rest of the plugin.

Settings (`.env`, see `.envdefault`): `EDY_RDP_SELKIES_AUTH_TTL`, `EDY_RDP_SELKIES_IDLE_TTL`,
`EDY_RDP_SELKIES_CPU_QUOTA`, `EDY_RDP_SELKIES_MEMORY_MAX`, `EDY_RDP_SELKIES_SESSION` (`desktop` or one program),
`EDY_RDP_SELKIES_BIN`. Apply with `systemctl restart edy-rdp-selkies-broker.service`.

## Tests

- `selkies/test_selkies_broker.py` (in `run_tests.sh`): issue, renew, attach, every deny case, rate limit,
  revocation (stop, unit gone, restart, bridge exit, idle), no secrets in logs, a real-socket relay against a fake
  Selkies (including upstream password injection), secret-file checks.
- `tests/js/selkies_client.test.js` (in `run_tests.sh`): framing, half-TTL renewal, re-issue, nothing touches
  storage/cookies/URL, the facade exposes no secret.
- `tests/selkies-e2e/run-container-e2e.sh`: a throwaway rootless-podman container with Cockpit, `deploy.sh
  --with-selkies`, and Playwright: Session modal, desktop, typing, TTL renewal, a second user, leak scan.

## Known limits

See `todo.md`: seccomp directives are not exercised in the nested test container; the Selkies session does not
appear in the Active Sessions tab yet; file transfer/apps/sharing/audio are deliberately off; mobile browsers,
GPU encoding and many concurrent sessions per host are unproven; the desktop is ephemeral.
