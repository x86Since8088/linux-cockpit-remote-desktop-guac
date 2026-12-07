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
