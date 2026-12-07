# Selkies desktop modes — design (draft, 2026-12-06)

Project: cockpit-guac-rdp (Remote Desktop for Cockpit), Selkies streaming option, currently 1.13.8 on edt1.
Status: **owner decisions recorded 2026-12-06 (section 8). Phase 1 (Separate account) is built in 1.14.0; the other phases are not.** Operational detail for phase 1: `docs/SELKIES.md`, "Separate account".

## 1. Why

Today's Selkies desktop ("This login") runs inside the user's own login session. It shares that session's D-Bus, runtime directory, sound server, portals and app instances.

That is why snaps, Steam and systemd scopes work. It is also why these leak to the physical screen:
- single-instance apps (Firefox, LibreOffice, Steam already open there);
- notifications, polkit prompts and portal dialogs;
- GNOME's own Log Out.

Each fix so far (X11-only env, DISABLE_WAYLAND, a Firefox profile, hidden entries) patches one symptom. The modes below remove the shared session instead.

## 2. The modes (one choice in the Session window)

| Mode | Runs as | Isolation from the physical session | Apps | State kept |
|---|---|---|---|---|
| **This login** (today) | the user | none (shared session) | everything installed on the host | the user's home |
| **Separate account** | companion account `<user>-selkies` | full session isolation (own bus, sound, runtime dir, user systemd) | everything installed on the host, snaps included | companion home + shared folder |
| **GNOME via Selkies** | the user, or the companion | GNOME's own headless session (as Isolated today) | full Ubuntu GNOME | as that account |
| **Private container** | rootless podman | full (own everything) | packaged in the image (+ phase 5 read-only host app maps) | **nothing** (disposable) |
| **Personal container** | rootless podman | full | as Private | **only** the mapped user folders |

The Session window adds a **"Use companion account" toggle** (owner, 2026-12-06; it replaced the "Desktop" select proposed here). It is a single checkbox with the name in a hint, e.g. "(eddie-selkies, isolated from your session)", remembered like Clipboard and Sound. It applies across the existing Session targets and is decided per target and engine by the `companion` field of `schema/session-types.json` (docs/SESSION-FORM.md; it replaced the `companionApplies(target, streaming)` table): enabled for Isolated + Selkies; disabled with a reason for Isolated + Guacamole ("Coming later: needs a managed credential for the companion"), Wayland desktop VNC ("Coming later": the relay's sway unit, gate and port are keyed by the caller's uid), console and virtual monitor ("Not applicable: this shows your own physical session"), the login screen, and remote RDP/VNC ("Not applicable"). Turning it on without an account shows the "Set up separate account" step. The broker's `mode` is `login` | `companion`. The later container modes (sections 5-6) would extend the same control. The broker's `probe` reports which modes are available on this host, and unavailable modes are shown disabled with the reason (same pattern as the Streaming selector).

## 3. Separate account (companion)

**Account**
- Name `<user>-selkies` (e.g. `eddie-selkies`), a normal uid ≥ 1000. Snaps, the user systemd manager and logind all need a normal uid.
- Created ONLY by the Selkies enabling tooling inside Cockpit Remote Desktop: the user turns the mode on in the Session window, and the root broker provisions the account. Nothing else creates companions. The password is random (never shown or stored for the user). The user reaches the companion's desktop with their OWN credentials: Cockpit login → broker maps uid → companion. For a shell as the companion, use `sudo -iu <user>-selkies` or `ssh` from an account that holds known credentials (owner decision 3).
- Mapping file `/etc/edy-rdp/companions` (root 0644) holds `<uid> <companion-uid> <companion-name>` (disabled ones move to `companions.disabled`). The broker trusts only this file, plus SO_PEERCRED of the caller.
- Random password set through `chpasswd` on stdin (never shown); locked by `companion-disable`. No SSH: a `DenyUsers` drop-in. Hidden from the GDM user list: AccountsService `SystemAccount=true`.
- Shell `/bin/bash`, so terminals work. **Never in `sudo`/`adm`.**
- Groups: `render`, `video` (GPU) and, per the owner's decision, **the user's own group (`eddie`)**.

**⚠ Decision needed: home folder exposure.**
- `/home/eddie` is `drwxr-x--- eddie:eddie`. Group membership therefore gives the companion **read access to the whole home folder**: ssh keys under `~/.ssh` are 0600 so stay safe, but browser profiles, documents and `.config` are readable wherever they are group-readable.
- Options:
  - (a) accept that;
  - (b) keep the group but `chmod 0710 /home/eddie`, so the companion can only enter paths it knows, such as the shared folder;
  - (c) no group, ACLs on the shared folder only.
- **Owner decision (2026-12-06): the companion joins the main user group, so option (a), group read of the home, is accepted.** The shared folder below still gives both sides a group-writable place.

**Shared folder**
- `/home/eddie/Remote-Shared`: group `eddie`, mode 2770, default ACL `g::rwx`, so files either side creates stay writable by both.
- A symlink to it in the companion's home.

**Broker changes**
- `start` with `mode=companion`:
  - turn on linger for the companion;
  - write the password file with an ACL for the companion uid;
  - start the same user unit `edy-rdp-selkies.service` in `<companion>@.host`.
- The socket is `/run/user/<companion-uid>/edy-rdp-selkies.sock`. `attach` checks caller uid → mapped companion, so only the owning user can attach.
- `list`/`stop`/Log off work by the caller's uid → mapped companion.
- One desktop per (user, mode).

**What simply works because it is a real separate session**
- Firefox, LibreOffice and Steam are their own instances, with no wrappers or profiles.
- Notifications, polkit prompts and portal dialogs appear inside Selkies.
- Its own PipeWire. The companion has no seat, so no hardware devices: the private null sink becomes its only and default sink.
- GNOME Log Out or Lock act on the companion's session only.

**Steam**
- Each account has its own Steam install.
- A shared library folder (group-writable, default ACL) is possible, but Steam is picky about libraries owned by another uid. Phase-1 default: separate libraries. A shared library is optional, after a test.

**Retire with the mode:** the X11-only env and the Firefox wrapper still apply (no harm), but the private-sink/PULSE_SINK trick is no longer needed.

## 4. GNOME via Selkies (owner: "excellent option")

GNOME 50 cannot run inside Selkies directly:
- there is no X11 session;
- mutter no longer nests;
- Selkies cannot capture GNOME's PipeWire screencast.

Instead, **reuse the RDP path that already works** and let Selkies carry it:
- A Selkies X11 desktop whose only program is **xfreerdp3 full-screen**, connected to gnome-remote-desktop:
  - 3390 headless Isolated GNOME (today's Isolated session);
  - 3389 virtual monitor / mirror (console).
- That is the existing bridge (Xvfb + xfreerdp3), with Selkies replacing x11vnc + guacd as the encoder. Wins:
  - Selkies' H.264 stream;
  - Opus audio: xfreerdp3 `/sound` plays into the private sink → Selkies;
  - fullscreen/mouse capture;
  - the Esc-hold work.
- Credentials: the same door-key / managed-credential flow the relay uses today. The broker asks the relay's control API for a session token, never handles the user's password, and passes the credential to xfreerdp3 via a 0600 file, never argv.
- Runs as the user (This login) or as the companion. Containers in phase 6.
- **Purpose (owner decision 7):** give the console mirror and the virtual monitor Selkies access as well as Isolated.
- **Performance:**
  - By design, the fastest Selkies option is Selkies' **own** desktop (This login / Separate account): one capture, one encode.
  - Every GNOME path encodes twice: grd encodes RDP, xfreerdp3 decodes into Xvfb, then Selkies encodes H.264.
  - Between the GNOME paths, Isolated is *expected* to beat the console mirror. It renders a headless session at the browser's size, while the mirror captures the physical screen at its native resolution. **This is not measured yet.**
  - Phase 2 measures frame rate, input-to-photon latency and CPU for Isolated, mirror and virtual through Selkies vs Guacamole. The Session window then labels the measured best option.

## 5. Containers

Common to both container modes:
- **Rootless podman** (5.7 on edt1), started by the broker in the **companion's** user manager, or the user's if no companion. Following the podman-in-podman placement standard where the host requires it.
- **Image** `localhost/edy-rdp-selkies-desktop:<release>`:
  - base `ubuntu:<host release>`, digest pinned;
  - Selkies (same version as the host);
  - Xvfb, dbus, pipewire + wireplumber;
  - Xfce (default) or Plasma.
  - Apps installed in the image: Firefox (deb from Mozilla's repo; not snap — snaps cannot run in a container), LibreOffice, a terminal.
  - Built by `deploy.sh --with-selkies-image`; rebuilt on update.
- **Inside:** its own D-Bus and PipeWire, whose default sink is a null sink, so audio needs no tricks. Selkies listens on a UNIX socket bind-mounted out to `/run/user/<uid>/edy-rdp-selkies-<mode>.sock`. The broker attaches exactly as today, with **no network port published**.
- **Hardening:**
  - `--read-only` root, `--tmpfs /tmp`;
  - `--security-opt no-new-privileges`, `--cap-drop ALL`, default seccomp;
  - `--device /dev/dri/renderD128` for GPU;
  - CPU/memory/pids limits from `.env`.
  - `--userns=keep-id` (Personal), so mapped files keep the user's ownership.
- **Network:** a default slirp/pasta outbound network for browsing. The Private-mode setting `EDY_RDP_SELKIES_PRIVATE_NET=on|off` lets the owner run it offline.
- **Lifetime:** End session / Log off / idle TTL → `podman rm -f`. Nothing survives except the Personal mounts.

**Private container:** `--rm`, home on tmpfs, no volumes. A disposable desktop: every run starts clean.

**Personal container (owner decision 6): the whole home is mounted at the identical path** (`-v $HOME:$HOME`, `--userns=keep-id`), so files and paths match the host exactly.
- Everything else in the container (the image, /tmp, /var, /etc) is fresh each run.
- App settings written INTO the home do persist, because they are the user's real dotfiles.
- The container's apps are debs (Firefox at `~/.mozilla`, LibreOffice at `~/.config/libreoffice`). The host's snaps keep theirs under `~/snap/...`, so the two do not share profiles or fight over profile locks.
- Open item: a deb app with the same config path as a host deb app running at the same time (e.g. both using `~/.mozilla`) would clash. Check this when the app list is chosen.

## 6. Read-only host application maps (phase 5 — needs more planning, per owner)

Goal: use host-installed apps inside containers without installing them in the image. The variants, easiest first:

1. **Flatpak (cleanest):** bind `/var/lib/flatpak` read-only. Flatpak apps are self-contained runtimes, so they run in any container that has `flatpak` + bubblewrap (nested user namespaces needed). *Open:* bubblewrap inside rootless podman.
2. **/opt apps** (self-contained tarballs: some games and vendor apps): bind specific `/opt/<app>` read-only. Low risk.
3. **/usr from the host:** bind `/usr` read-only over the image's `/usr` (image built from the same release). Every deb app becomes available. *Risks:*
   - the image and host must match exactly;
   - host updates change libraries under a running container;
   - `/etc` and `/var/lib/dpkg` mismatch.
   Needs a design of its own.
4. **Snaps:** not possible (snapd, AppArmor and systemd are host-only). The companion account covers snap apps.

Each variant is a per-mode opt-in list in `.env`. Default: none.

## 7. Phases

1. **Companion account mode:**
   - account provisioning (opt-in);
   - home-exposure option (b);
   - shared folder;
   - broker mapping;
   - Desktop select in the Session window;
   - tests;
   - Architecture tab lane.
2. **GNOME via Selkies:** xfreerdp3-in-Selkies for console mirror, virtual monitor and Isolated, plus the performance measurement and the "best performance" label.
3. **Private container:** image build, broker start/stop, no persistence.
4. **Personal container:** folder maps.
5. **Read-only host app maps:** flatpak first, then /opt, then /usr research.
6. **GNOME in a container:** headless gnome-shell + gnome-remote-desktop inside the container, carried by the phase-2 path.

Each phase is one PR, deployed and live-checked before the next.

## 8. Decisions needed from the owner

1. ~~Companion name pattern~~ → **`<user>-selkies`**.
2. ~~Home exposure~~ → **companion joins the main user group (group read of the home accepted)**.
3. ~~Who creates companions~~ → **only the Selkies enabling tooling in Cockpit Remote Desktop; random password, never presented**.
4. ~~Container desktop~~ → **Xfce**.
5. ~~Private network~~ → **online**.
6. ~~Personal folders~~ → **mount `~` identically**.
7. ~~GNOME via Selkies~~ → **purpose: Selkies access to the NON-isolated GNOME options (console mirror, virtual monitor); Isolated too. Label the fastest Selkies option once measured (section 4).**

## 9. Phase 1 as built (1.14.0)

- Toggle model, broker ops, host changes, admin gate and manual deletion: `docs/SELKIES.md`, "Separate account".
- Added after the first draft (owner): the companion's home gets a link `<user>-home` to the real home next to `Remote-Shared`, plus GTK bookmarks for both.
  The companion can browse the real home read-only, except group-writable places such as `Remote-Shared` (the main-group decision above).
- Not built, shown disabled: Isolated + Guacamole, Wayland desktop (VNC). Tracked in `todo.md`.

## 10. Session timers, Keep Running and the cleanup warning (1.16.0; owner decision 8, 2026-12-06)

Each Selkies desktop has three timers and a Keep Running switch.

| Timer | Counts | Ends the desktop when | Default |
|---|---|---|---|
| **Disconnected** | no browser stream attached (closing the tab or losing the network counts) and no session-key activity | `now - last activity >= timer` | per mode, below |
| **No input** | a browser is attached but there has been no real input | no keyboard, mouse, touch or gamepad input for the timer | off (0) |
| **Maximum lifetime** | total time since the desktop started | `now - start >= timer`, whatever the activity (also while connected, also under Keep Running) | off (0) |

**Keep Running** (a toggle): the disconnected and no-input timers never end the desktop, and no idle or disconnected warning is shown (a small "Keep running" badge instead). The maximum lifetime, if set, still applies. The administrator can turn the toggle off for everyone with `EDY_RDP_SELKIES_ALLOW_KEEP_RUNNING=0`.

- **Defaults per desktop type** (an unset disconnected timer falls back to `EDY_RDP_SELKIES_IDLE_TTL`, 900 s, minimum 60 s):

  | Disconnected | No input | Lifetime | Applies to | Disconnected default | Built |
  |---|---|---|---|---|---|
  | `EDY_RDP_SELKIES_IDLE_TTL_LOGIN` | `EDY_RDP_SELKIES_INPUT_IDLE_TTL_LOGIN` | `EDY_RDP_SELKIES_MAX_LIFETIME_LOGIN` | This login | 900 s | yes |
  | `..._IDLE_TTL_COMPANION` | `..._INPUT_IDLE_TTL_COMPANION` | `..._MAX_LIFETIME_COMPANION` | Separate account | 3600 s | yes |
  | `..._IDLE_TTL_PRIVATE` | `..._INPUT_IDLE_TTL_PRIVATE` | `..._MAX_LIFETIME_PRIVATE` | Private container | 900 s | parsed, no effect until the container phase |
  | `..._IDLE_TTL_PERSONAL` | `..._INPUT_IDLE_TTL_PERSONAL` | `..._MAX_LIFETIME_PERSONAL` | Personal container | 3600 s | parsed, no effect until the container phase |

  Non-zero values are 60 to 604800 s. The broker logs the effective values at start.
- **Per-session overrides.** The Session window (Isolated + Selkies) has Keep Running and three fields, in minutes; empty or 0 means "use the default". They are sent with `start`, only when you edited a field (otherwise a running desktop keeps its own settings, and the fields show them). The Active Sessions tab lists each Selkies desktop with its state, effective timers and countdowns, and an Edit timers action; both use the broker ops `start` (`timers`) and `set-timers`. Only the owner (or an administrator, by public handle) may change them; a companion account may not. The broker validates every value (whole seconds, 0 or 60..604800, known keys only) and never trusts the page.
- **Caps (a placeholder for policies).** `EDY_RDP_SELKIES_MAX_DISCONNECTED`, `EDY_RDP_SELKIES_MAX_INPUT_IDLE`, `EDY_RDP_SELKIES_MAX_LIFETIME` (0 = no cap) clamp what a session may ask for; the reply lists the clamped names. When a cap is set, "off" for the no-input or lifetime timer becomes the cap. Per-user and per-group policies that assign these maxima are a LATER phase: they will replace the one function `Broker.limits_for(uid, mode)`.
- **What counts as input.** The broker looks at the page-to-Selkies messages on the attach stream: mouse (`m,`, `m2,`; touch arrives as mouse), key down/up (`kd,`, `ku,`) and gamepad buttons/axes (`js,b,`, `js,a,`). Key resets and heartbeats (`kr`, `kh,`, `js,h`), pointer-lock, FPS/latency/stats, pings, resize, bitrate and clipboard messages are never input. The broker is the right place: it sees the real stream whatever page opened it, needs no cooperation from the sandboxed Selkies frame (which a page-to-broker report would depend on), and a keepalive cannot be mistaken for input because the classification is an allow-list of prefixes.
- **Broker restart.** The session table used to be memory only: a broker restart (a deploy) kept the desktop unit running but forgot the session, so a later Connect made a new session with the default timers. Each session's settings (owner, mode, start time, overrides, Keep Running; no key, no handle) are now saved to `/run/edy-rdp/selkies-sessions.json` (root, 0600) and re-adopted at start for every desktop whose unit is still running with the same invocation. After a restart the page's old handle is gone, so it says the desktop was logged off; press Connect and it attaches to the same desktop with its settings. The disconnected and no-input clocks restart at the restart; the lifetime keeps counting from the real start. A reboot ends the desktops, so nothing is restored then.
- **Warnings** (reported by `list` rows and `probe`'s `modes.<mode>`, kept in step with the older fields, which are unchanged):
  - `idle_ttl`, `idle_left` (whole seconds, never negative, null while a stream is attached or Keep Running is on), `warn`: the disconnected timer;
  - `input_ttl`, `input_left`, `input_warn`: the no-input timer (null unless attached);
  - `life_ttl`, `life_left`, `life_warn`: the lifetime; `keep`; `overrides`.
  A warning starts `EDY_RDP_SELKIES_IDLE_WARN` seconds (default 300, minimum 30, at most half of that timer) before cleanup.
  - While the page is open it polls `probe` every 30 s (10 s while a warning is showing). A disconnected desktop in warning gets one toast per desktop per warning period, updated in place: "Your <mode> desktop will be removed in N min. Reconnect to keep it." (plus " Everything in it is lost." for a mode whose schema says `lostOnCleanup`; none today), with a Reconnect button that runs the same action as Connect. While connected, a no-input warning says "No input for N min; this desktop will be removed in M min. Move the mouse to keep it." and the lifetime gets its own warning before the hard limit.
  - On reconnect the status line says "Reconnected; the desktop had N min left."
  - The texts, mode labels, the `lostOnCleanup` flag and the poll intervals are declared in `schema/session-types.json` (`x-idle`); the timer fields are schema fields (`keep`, `tdisc`, `tinput`, `tlife`).
  - The toast only appears while the Remote Desktop page is open; there is no browser notification or push. A desktop with nobody watching is still removed on time.
