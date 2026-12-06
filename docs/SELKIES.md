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
`<iframe sandbox="allow-scripts">` with **no `allow-same-origin`**: an opaque origin that cannot reach
`parent.cockpit`/`top.cockpit` (including an elevated superuser channel), the page's DOM, cookies or storage, and cannot
open a Cockpit channel of its own. Sandbox tokens deliberately absent: `allow-same-origin` (the whole point),
`allow-top-navigation`, `allow-popups`, `allow-forms`, `allow-modals`, `allow-downloads`, `allow-pointer-lock` (the
client uses it only for its gaming mode, which is hidden). Fullscreen and clipboard are Permissions-Policy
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
| revocation | keys, handles and streams are dropped when the session ends (explicit End session, unit stopped or restarted, idle for `EDY_RDP_SELKIES_IDLE_TTL`) and the keys and streams of a bridge are dropped when that bridge process exits |
| uid policy | `start` (and `probe`) refuse uid 0, uids outside `UID_MIN`..`UID_MAX` of `/etc/login.defs`, the relay account (`edy-relay`: its primary group is the socket group, so it can reach the socket), unknown uids and `nologin`/`false` shells, with the same `denied`; `edy-rdp-selkies-start prepare` and `run` apply the same rule (belt and braces) |
| resources | per-uid (16) and global (128) connection caps; the first byte of a request must arrive within 30 s, and every frame must be complete within 15 s of its first byte (an absolute deadline, so a dribbling client is cut off), at most 8 requests per short connection; declared sizes are capped (64 KiB control, 8 MiB data) before any buffer is allocated and read into one preallocated buffer; `probe` is cached 5 s; `start` is throttled to one per 2 s per uid; **successful** `issue`/`renew` are rate limited too (30 per minute per uid) |
| stream slots | `check_attach` reserves the slot under the broker lock; after the upstream connects the slot is re-validated against the live session generation, and a session that ended in between closes the reservation (nothing attaches to a dead session) |
| upstream peer | after `connect()` and BEFORE any byte (the password) is sent, `SO_PEERCRED` of the upstream socket must be the session uid and its pid must belong to that uid (the same check guards the readiness probe), so a user cannot swap a socket of another uid into their runtime directory |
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
`EDY_RDP_SELKIES_CPU_QUOTA`, `EDY_RDP_SELKIES_MEMORY_MAX`, `EDY_RDP_SELKIES_SESSION` (`desktop` or one program),
`EDY_RDP_SELKIES_BIN`. Apply with `systemctl restart edy-rdp-selkies-broker.service`.

## Tests

- `selkies/test_selkies_broker.py` (in `run_tests.sh`): issue, renew, attach, every deny case, rate limit,
  revocation (stop, unit gone, restart, bridge exit, idle), no secrets in logs, a real-socket relay against a fake
  Selkies (including upstream password injection), secret-file checks.
- `tests/js/selkies_client.test.js` (in `run_tests.sh`): framing, half-TTL renewal, re-issue, nothing touches
  storage/cookies/URL, the facade exposes no secret, supersede handling (no local re-attach, Take it back, renewals are not
  attaches). `tests/js/selkies_shell.test.js`: the shell helpers (self-fetch filter, font stripping, data: worklets), hashes.
- `tests/selkies-e2e/run-container-e2e.sh`: a throwaway rootless-podman container with Cockpit, `deploy.sh
  --with-selkies`, and Playwright: Session modal, desktop, typing, TTL renewal, a second user, leak scan, no CSP refusal / AudioWorklet error on load, a second login of the same
  user superseding the first (no ping-pong, Take it back).

## Known limits

See `todo.md`: seccomp directives are not exercised in the nested test container; the Selkies session does not
appear in the Active Sessions tab yet; file transfer/apps/sharing/audio are deliberately off; mobile browsers,
GPU encoding and many concurrent sessions per host are unproven; the desktop is ephemeral.
