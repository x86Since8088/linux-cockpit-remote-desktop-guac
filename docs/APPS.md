# Applications (since 1.17.0, phase A1)

The **Applications** tab streams one application on its own, in the same sandboxed Selkies frame as the desktop, without a panel or a
taskbar around it. You keep a catalog of applications; each has a profile; Launch starts it (or reconnects to it, if it is running).
Several applications and your desktop can run at the same time. When the application exits, its session ends and its files are removed.

Phase A1 runs an application **in your login** (This login) or **as your separate account** (Separate account). **Containers are
phase A2**: the option is in the form, disabled with the reason "Containers arrive in phase A2", and the broker refuses a profile that
asks for it.

## What you see

- **Catalog**: one card per application (name, where it runs, badges, the command). Launch (or "Running - Connect" when it is
  already running), Edit, Duplicate, Delete. Applications from the administrator's catalog carry an **admin** badge and cannot be edited
  or deleted here (Duplicate makes your own copy).
- **New application** and **Edit**: a form generated from `schema/apps-page.json`. A field that cannot be used says why (the Separate
  account choice, Openbox and Matchbox when the host package is missing, Containers).
- **Add from installed apps**: reads the desktop entries of this host *as you* (`/usr/share/applications`,
  `/var/lib/snapd/desktop/applications`, the Flatpak exports, `~/.local/share/applications`), skips `NoDisplay`, `Hidden` and terminal
  entries, turns the `Exec=` line into an argument list (field codes such as `%u` and `%F` are removed, nothing is run through a shell), and
  opens the editor with it. Snap applications are marked "This login / Separate account only".
- **Active Sessions** lists each application session with its name and icon, **Connect**, **Stop** and **Edit timers**.
- **Pop-out** opens the application you are watching in its own window, which re-attaches to it.

## Profile format

A profile is one JSON file, `schema/app-profile.json` (`$id` `edy-rdp:schema:app-profile`):

| Field | Meaning |
|---|---|
| `id` | `^[a-z0-9][a-z0-9-]{0,47}$`; the file name (`<id>.json`) and the instance name (`edy-rdp-selkies-app@<id>.service`) |
| `name`, `icon` | shown on the card; the icon is a theme icon name or a file under `/usr/share` |
| `command` | the program and its arguments as a **list**; no shell (quotes, pipes and `$VARIABLES` are plain text). The first item cannot start with `-` |
| `cwd` | `~`, empty or an absolute folder (an unusable folder falls back to your home) |
| `runs_in` | `login` \| `companion` \| `container` (A2) |
| `wm` | `""` (host default) \| `selkies` \| `openbox` \| `matchbox` |
| `session` | the Session window's own fields, by `$ref` to `schema/session-types.json`: `resolution`, `scale`, `audio`, `clipboard`, `keep`, `tdisc`, `tinput`, `tlife` (minutes; empty = the host default) |
| `env` | extra environment variables: `^[A-Z_][A-Z0-9_]*$`, at most 32, none on the deny list below |

The deny list (`x-env-deny`) names the variables that would send the application to another display, bus, home or sound sink or
change what is preloaded (`DISPLAY`, `WAYLAND_DISPLAY`, `XAUTHORITY`, `XDG_RUNTIME_DIR`, `DBUS_*`, `PULSE_*`, `HOME`, `LD_*`, `GDK_BACKEND`,
`QT_QPA_PLATFORM`, ..., and the prefixes `SELKIES_`, `EDY_RDP_`, `LD_`, `XDG_SESSION_`). The page, the broker and the launcher each check it.

## Where profiles live

| Who | Where | Written by |
|---|---|---|
| You | `~/.config/edy-rdp/apps/<id>.json` | the page, as you (`cockpit.file`); the root broker never reads your home |
| Administrator | `/etc/edy-rdp/apps.d/*.json` | root; read-only in the page ("admin" badge). Only root-owned files that are not group/other-writable, whose name matches their `id`, are used |

An administrator's application is launched by **id**: the broker reads the file itself. Your own is launched by sending the **whole
profile** over the Cockpit channel; the broker validates it again against the same schema (it never trusts the page) and refuses what
does not validate. A user id that equals an administrator id would share one running instance, so the editor refuses to reuse one.

## How a launch works

1. The page sends `{"op":"start","mode":<runs_in>,"app":<profile>}` (or `"catalog":<id>`). `resume` (`{"op":"resume","mode":m,"app":<id>}`)
   re-attaches to a **running** application and never starts one.
2. The broker (root) validates, refuses containers, checks the cap, and keys the session `(uid, mode, app)`. The desktop is
   `(uid, mode)`, so an application and the desktop are separate sessions of the same user. The cap is `EDY_RDP_SELKIES_MAX_APPS`
   (default 4 per user; the desktop does not count). Starting an application that is already running just attaches.
3. `edy-rdp-selkies-start prepare-app` stores the validated profile **root-owned, mode 0600, with an ACL entry for that one uid** in
   `/run/edy-rdp-selkies-secret/<uid>-app-<id>.json`. It arrives on the helper's **standard input**: nothing about the application (the
   command, the arguments, the environment) is ever on a root process's command line, in a unit file or in the audit log.
4. The broker starts the **templated user unit** `edy-rdp-selkies-app@<id>.service` in the user's own manager (or the separate account's),
   like the desktop's unit: its own socket (`edy-rdp-selkies-app-<id>.sock`), password, private audio sink and limits.
5. The unit runs `selkies session --host --session "edy-rdp-selkies-app-exec <id>"`. The launcher runs as the user, reads the one file
   addressed to it, **checks it again** with the same code (`selkies/edy_rdp_apps.py`), builds the environment (the session's X11-only
   variables plus the profile's validated ones) and runs the argument list. Same environment as the desktop: `GDK_BACKEND=x11`,
   `QT_QPA_PLATFORM=xcb`, `XDG_SESSION_TYPE=x11`, no `DISPLAY` of the physical desktop.
6. **The application exiting ends the session.** Selkies restarts a session command that exits (`--app-restart=false` does not stop
   it), so the launcher stops the unit itself; the broker's sweeper then ends the session and removes the files, and releases the user's
   manager only when nothing else of that user is running.

The broker's systemd sandbox is unchanged: the profile reaches the secret directory it already may write, and everything that needs
the user's identity runs as the user.

Timers, Keep Running and the warnings are the desktop's (docs/SELKIES-MODES.md section 10), per application session: the profile's
`session.tdisc/tinput/tlife/keep` become that session's settings (clamped by the same caps), Active Sessions can edit them, and the page
warns before cleanup with the application's name.

## Window management

A single application needs a window manager that keeps its window filling the stream, keeps dialogs on top, and follows the browser
window's size. Setting: `EDY_RDP_SELKIES_APP_WM=selkies|openbox|matchbox` (`selkies-desktop` is an alias of `selkies`); a profile's `wm` overrides
it. The default is **Selkies' own window manager with the application alone** (`--wm`, no panel: `--desktop=false|locked`,
`--wm-maximize=true|locked`): nothing to install. Openbox and Matchbox are **optional** host packages; the Dependencies tab lists them, the
editor shows them disabled ("Optional host package: openbox.") when missing, and an application that asks for one that is not installed
gets Selkies' own.

Compared inside a throwaway container (Openbox, Matchbox, Xfwm4) and, for Selkies' window manager, a host-isolated Selkies run:

| Window manager | Maximised, follows resize | Dialogs and file pickers | Second window | Popups, tooltips | Fullscreen | Idle CPU / RSS | Package |
|---|---|---|---|---|---|---|---|
| **Selkies built-in (default)** | maximised, title bar kept; resize-following NOT verified headless | centred, on top | maximised | work | honoured | 0 / about 16 MB | none (in Selkies) |
| Openbox (maximise-all rule) | yes (a Qt window did not re-maximise after leaving fullscreen) | centred, on top | maximised | work | works | 0 / about 19.5 MB | 28 packages, about 78 MiB |
| Matchbox (`-use_titlebar no`) | yes | centred, on top | fills the screen | work | works | 0 / about 12 MB | 3 packages, under 1 MiB |
| Xfwm4 | did not manage a bare display (needs xfconf and D-Bus from a full Xfce session) | n/a | n/a | n/a | n/a | n/a | 12 packages, about 6 MiB |

The default stays Selkies' own because it passes everything that could be checked without a package, adds nothing to install, and is the
shell the desktop already uses. Matchbox is the lightest alternative and the one to try if a toolkit misbehaves; Openbox is the one with a
maximise-all rule and a Qt caveat. Xfwm4 is not offered.

## Applications that hand off to a running copy of themselves

An application that finds a running instance and asks it to open a window (Firefox, over its remote protocol or the snap's shared profile)
would open that window on your **physical** desktop, not in the stream. Since 1.18.0 this is a **shim** (`docs/SHIMS.md`), not a table in
`schema/app-profile.json` (the former `x-single-instance` is gone):

| Command (base name) | Shim | What it does |
|---|---|---|
| `firefox` (any path, the snap launcher too) | `shims/firefox-selkies-profile.yaml` | its `wrapper` step runs Firefox through `edy-rdp-selkies-shim wrap firefox-selkies-profile` with its own profile `selkies` (created once), so it has its own instance on the Selkies display and a second launch reuses that; the physical Firefox and its profile are untouched; for the snap it also hands the Selkies X cookie to the snap's data directory. The same shim shadows the `firefox_firefox.desktop` entry inside the Selkies desktop |

To add one: write a shim with a `wrapper` step (or an `exec` list for the program to find) and a `match` on the command's base name or snap;
nothing else changes. Applications without a shim run as given; if one still hands off to a running copy, it needs a shim (or the Separate
account, which has its own session bus).

## Shims per application

The application editor has a **Shims** section (since 1.18.0): the shims that match this application and mode, each with a switch when the shim
allows one (`user_toggle`), "(always)" when it does not, and the reason when it cannot apply here. The choice is the profile's
`shims` object (`{"steam-shared-library": true}`), validated by `schema/app-profile.json` and again by the broker, which rejects an id that
is not a loaded shim with a user toggle (`bad-shim`).

## Add a field with one schema edit

1. `schema/app-profile.json`: add the property (type, pattern, limits). The page, the broker and the launcher validate with it.
2. `schema/apps-page.json`: add the same name under `properties` (a `$ref` to the profile property), an entry in `x-fields` (`id`, `kind`
   text|lines|env|select|checkbox, `path` in the document, `label`, `hint`, `assist`, `errorText`, rules with `readonly`), the name in `x-order` and in a
   `x-sections` entry. The editor, the round trip and the validation follow.
3. A value the launcher must act on: read it in `selkies/edy-rdp-selkies-app-exec.py` (`build_env`, `build_argv`, `main`).
4. Add a case to `tests/app_profile_cases.json` (the broker's and the page's validators both run it).

Every field needs an assist (a drop-down, a derived value, the desktop-entry import) or a written justification; the schema records it
in `assist`. `tests/js/apps_ui.test.js` and `tests/apps_test.py` fail if the order, the sections, the properties and the ids drift apart.

## Operating notes

- `EDY_RDP_SELKIES_MAX_APPS` (1-32, default 4), `EDY_RDP_SELKIES_APP_WM` (default `selkies`) in `.env`; restart `edy-rdp-selkies-broker.service`.
- `probe` carries `apps` (the caller's application sessions with their timers), `max_apps`, `app_wm` and `app_wms`; `list` rows of an
  application carry `app`, `app_name`, `app_icon`.
- Nothing listens on TCP; each instance has its own unix socket. No CSP is loosened (icons are read as files and shown as `data:` images).
- Not in A1: containers (A2), per-user application policy, application-specific audio routing beyond the per-session sink.


## Where an application opens: the `open_in` session field (1.17.1)

`session.open_in` (`page` | `popout`, the Session window's own field; labels "This page" / "Pop-out window"). **Applications default to `popout`**; a profile
saved without the field means `popout`; set `page` to embed the application in the Connect tab as in 1.17.0. The Session window's value for a desktop defaults
to `page`.

For `popout`, Launch, "Running - Connect", Active Sessions Connect and the idle toast's Reconnect all go through `GuacSelkiesUI.openApp`: `window.open` is
called synchronously in the click (a pop-up blocker only allows that) with the window name `edy-rdp-app-<id>`, so a second click focuses the same window. The
URL is `#seat&target=isolated&stream=selkies&app=<id>&appmode=<mode>&appname=<name>&go=1`; the window issues its own key and starts the application (a launch
reads the request the opener left in `localStorage` key `edy-rdp-app-launch-<id>`, valid one minute, removed when read) or re-attaches to the running one.
It never shows the Session modal and a refresh reconnects to the same application. If the browser blocks the window, the Applications tab and a toast say so
and offer **Open window** (a fresh click). Closing the window only disconnects; the application keeps running under its timers and Keep Running.


## The application bar (1.19.0)

An **application pop-out** (and only that: not the Applications tab, not a desktop pop-out) has a bar of app controls, declared in
`schema/apps-page.json` under `x-appbar` and rendered by `appbar.js` (groups, items, the rules that disable an item and say why, the confirmation
texts). It lives inside the pop-out's floating menu (see "The pop-out menu" below), in this order:

| Group | Items |
|---|---|
| Application | icon, name, the account (This login / Separate account (name)), a "Keep running" badge |
| Session | a live countdown to idle cleanup (from `list`: `input_left` while connected, `idle_left` while not, `life_left` as the limit), Keep Running, Edit timers... (the `set-timers` op by sid) |
| App | **Close app**, **Force quit**, **Restart app**, **New copy** (disabled: "Multiple copies arrive in phase A1.5b") |
| Windows | disabled: "Window list arrives in phase A1.5c" |
| Clipboard and files | the clipboard buttons of the menu, **Upload...** into the working folder, **Download...** from it (a picker that lists only that folder and its subfolders) |
| View | Fullscreen, Capture mouse, **Mute** (client-side: the sandboxed frame suspends its audio; the stream keeps running), **Fit to window** (the session's Resolution field: `window` or a fixed size; applies when you connect again) |
| Settings and logs | **Edit app settings** (opens the editor in the opener's Applications tab, or here when the opener is closed), **Recent log** |

A disabled item always says why (its tooltip, `data-reason`). Force quit and Restart ask first.

### Control channel (broker -> launcher)

The broker ops `app-close`, `app-kill`, `app-restart`, `app-log`, `app-ls`, `app-get` and `app-put` act on the caller's **own** application session,
named by its sid (`public`). They are owner-only, uid-checked like `resume`: another user, an administrator and a companion account get the same
answer as for a session that does not exist (a companion caller is refused before the dispatch). They reach the launcher through
`<runtime dir of the run-as user>/edy-rdp-selkies-app-<id>.ctl`, a UNIX socket (mode 0600) that the launcher listens on and that **only root may use**
(`SO_PEERCRED`; the application, which runs as the same user, is refused). Before sending a byte the broker checks that the socket is served by the
run-as uid, as for the Selkies socket. One JSON line each way (`selkies/edy_rdp_appctl.py`); the command table is fixed, and the window tracker of
design 9.10 adds its commands to the same table.

- **Close app** sends `WM_DELETE_WINDOW` to the application's top-level windows on the session's display with **python3-xlib** (already a prerequisite,
  for the bridge clipboard helper): no new host package, no `xdotool`/`wmctrl`. A window manager that reparents windows into frames is handled (the
  frame's children are looked at). If no window accepts the request (or python-xlib or the display is not available) the application's process group
  gets SIGTERM at once with the message "No window accepted a polite close (...)"; if windows were asked and the application is still there after 10 s
  it gets SIGTERM then.
- **Force quit** is SIGKILL to the application's process group (it is started in its own group).
- **Restart app** stops the application's group (SIGTERM, SIGKILL after 5 s) and runs the command again **inside the same session**: same unit,
  display, Selkies stream and sid, so the pop-out stays connected. A normal exit still ends the session; only a restart the owner asked for does not.
  At most five restarts a minute.
- **Files** are read and written **by the launcher, as the run-as user**, never as root. The folder is the profile's `cwd` (the home folder when empty).
  Paths are walked with `openat` and `O_NOFOLLOW`; `..`, empty or `.` components, absolute names, NUL and symlinks are refused (a symlinked folder is not
  entered; a symlinked file is not downloaded or replaced). Uploads go in 32 KiB chunks over the framed broker protocol into a hidden temporary file
  that is renamed into place at the end; chunks must arrive in order; the total is capped by `EDY_RDP_SELKIES_MAX_UPLOAD` (bytes, default 512 MiB); a
  name that exists is refused unless the page sends the explicit overwrite flag (the page asks first). Downloads are read-only, 256 KiB at a time, regular
  files only. **Selkies' own file transfer was not used**: it is off in the session (`--file-transfers=none`), is served over HTTP routes that the broker's
  WebSocket-only proxy does not carry, and writes to a folder of its own rather than the working folder.
- **Recent log**: the launcher keeps the program's stdout and stderr in a ring (the last 2000 lines or 256 KiB) in memory and in
  `<runtime dir>/edy-rdp-selkies-app-<id>.log` (mode 0600); it still passes every line to the unit's journal. `app-log` returns the last N lines to the
  owner. Nothing but the program's own output goes in, and the program's environment has no session key or token (the launcher also drops any
  `EDY_RDP_*`/`SELKIES_*` variable whose name says password, key, token or secret); `tests/apps_test.py` checks both.

### The pop-out closes with its target (1.19.0)

When the application session a pop-out shows ends - the application exited or was force-quit, a timer ran out, it was stopped from Active Sessions or
another page, or the user logged off - the broker sends an explicit control frame on the pop-out's attach stream, before it closes it:
`{"event":"target-closed","sid":<sid>,"target":{"sid":<sid>},"why":"app-exited|stopped|idle|lifetime|logoff"}`. It is **never inferred from a dropped
connection**: a network drop reconnects as before, and a **restart does not end the session**, so it sends nothing. (When Selkies' stream of an
application drops, the broker keeps the connection open for up to 6 s to learn whether the session ended, so the event arrives on that same stream.)
The pop-out posts a short notice to its opener (`postMessage` with the opener's own origin as target; the opener accepts same-origin messages only) so the
Applications tab can show "Remmina closed (app exited)" and refresh its cards, then closes itself through `popout-close.js` (1.21.0): the top-level window, else the opener closes it (same-origin message or
BroadcastChannel), else the ended view with **Close window** and **Launch again**. A shim's `lifecycle` (docs/SHIMS.md) can end the session on
`last-window-closed` / `dbus-name-lost` and keep the pop-out (`keep:true`). The event shape and the handler are generic (`target: {sid, win?}`): the per-window pop-outs of
phase A1.5c close through the same path with `win=` when their X window is destroyed.

**Instant close (`app-ended`, 1.22.2).** The launcher does not wait for the broker's 2 s sweep: when the program exits (or the lifecycle ends the session) it first sends the broker `{op:"app-ended", app, reason: exited|last-window-closed|dbus-name-lost, keep?}` on `/run/edy-rdp/selkies.sock`, then stops the unit. The broker authenticates by SO_PEERCRED (uid = the session's run uid) and the peer's unit cgroup (`edy-rdp-selkies-app@<app>.service` of that user's manager), rate limits (30/min/uid) and audits it, ends the session at once (the pop-out gets `target-closed` within milliseconds) and finishes the unit teardown in the background. The sweep stays as the fallback and finds nothing left to do for an ended session.

## The pop-out menu (1.19.0)

The control bar of every pop-out (desktop, virtual monitor, application) is no longer a strip along the top that takes space from the stream. A small
round, semi-transparent **menu button** floats over the stream (top-left at first, `hamburger.js`); the stream gets the whole window. A click opens the
bar's contents (all the old controls, plus the application bar in an application pop-out) as a panel under the button; Esc, a click outside, or a click
into the stream closes it. A mouse press on the button does not focus it, so the stream keeps the keyboard; opening it from the keyboard moves focus into
the panel and closing gives it back. Drag the button with the mouse, a pen or a finger: it stays inside the window, remembers its place per kind of window
(`localStorage` `edy-rdp-hamburger-desktop` / `-app`) and is re-clamped when the window is resized; the click that ends a drag is ignored. Nothing done on
the button or the panel is sent to the remote session. In fullscreen the button hides until the pointer reaches it.


## Windows of an application session (1.22.0, design 9.10 first slice)

The launcher tracks the session's top-level windows from X events (python3-xlib, no polling) and keeps, per window, a key (`w<xid>-<n>`; the counter
makes a reused X id a new window), title, class, pid, type (normal/dialog/menu/tooltip/other), the parent it is transient for and fullscreen state.
Opened, closed and retitled windows are written to the app log (the bar's **Logs**) and, as `window-open` / `window-close` audit lines with key, class
and title only, by the broker whenever it lists the windows. The broker ops `app-windows`, `app-win-focus` and `app-win-close` act on the caller's own
session by sid, like the other `app-*` ops.

The hamburger's **Windows** list (expanded by default since 1.23.1: shown whenever the menu opens, refreshed at once, and polled every `refreshMs` only while the menu is open and the list expanded; the **Windows** button collapses/expands it and the collapse is remembered for that pop-out's page only; schema fields `expanded` and `button` on the `windowlist` item) lists them (dialogs nested under their parent): a click switches to the window in the session; **Open in new window**
opens a browser window for that one window (`#seat&...&sid=<sid>&win=<key>`; the click is the user gesture, so no pop-up blocker); **Close** asks it to
close politely. A window pop-out raises its window when it attaches and closes itself when the window closes (`target-closed` with `target.win`, `why`
`window-closed`); a window it never finds is shown as closed.

Not in this slice: per-window cropping and zoom (a window pop-out shows the whole application display, with its window raised), automatic pop-out of every
new window (`app_windows: popout-each`), and pushing window events to the page (the page asks the broker every few seconds while the submenu or a window
pop-out is open).
