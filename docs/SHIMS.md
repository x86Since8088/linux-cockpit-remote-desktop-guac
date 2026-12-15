# Shims: small, declared adjustments for Selkies sessions (1.18.0)

A **shim** is one YAML file that says: "for this kind of session (This login or Separate account, a desktop or an application), do
these few fixed things". Everything the plugin used to do with one-off code, such as forcing X11, keeping portals out of the way,
copying the X cookie where a snap can read it, giving Firefox its own profile, hiding GNOME Settings and pinning the "Log off remote
desktop" launcher, is now a shim. So is the owner's request for Steam: "steam profile needs companion user link to the related steam
user profile".

* Shipped shims: `shims/*.yaml` (installed with the plugin, root-owned).
* Administrator shims: `/etc/edy-rdp/shims.d/*.yaml` (root-owned, not group/other-writable, no symlink, at most 64 KiB). A file with the
  id of a shipped shim replaces it.
* Format: `schema/shim.json` (JSON Schema 2020-12, `$id` `edy-rdp:schema:shim`). YAML is read with `yaml.safe_load` only
  (package `python3-yaml`, listed in `requires.txt`).
* Engine: `selkies/edy_rdp_shims.py` (decides: validate, match, check requirements and locks, expand paths),
  `selkies/edy_rdp_shim_run.py` (does: the verbs), `selkies/edy_rdp_mounts.py` (the mount calls), `selkies/edy_rdp_vdf.py` (Steam's
  `libraryfolders.vdf`), `selkies/edy-rdp-selkies-shim.py` (the command line, installed as `edy-rdp-selkies-shim`).

Every file is validated. An invalid one is **skipped and reported** (Dependencies tab, Self Tests, `edy-rdp-selkies-shim list`), never
partly applied, and never replaces the shipped shim it wanted to override. A SHIPPED shim that fails to load makes a Selkies session
refuse to start (`edy-rdp-selkies-start run` exits 3): without `x11-env` an application could open on the host's own screen.

## File format

```yaml
id: steam-companion-profile          # = the file name without .yaml
title: Use your own Steam profile and library in the Separate account    # shown in the editor
order: 200                           # lower runs first (default 100)
user_toggle: true                    # the application editor shows a switch (default: the shim is always on when it matches)
default_enabled: true                # the switch's default
match:
  app: {snap: steam}                 # snap | exec | desktop_id | profile_id of the application; app implies "application sessions only"
  runs_in: [companion]               # login | companion (This login | Separate account)
  session: [app]                     # desktop | app (default: both, or app when `app` is given)
requires:                            # all must hold, else the shim is "unavailable" and says why
  - kernel_idmap_mount: ext4         # kernel >= 5.12 and the owner's home on that file system
  - snap_plug_connected: "steam:home"
  - snap_installed: steam
  - command: openbox
  - shim_unavailable: other-shim-id  # "only when that one cannot apply" (a fallback)
lock:                                # refuse to launch while ...
  process:                           # ... a process of these accounts runs (any ONE of the globs matches)
    uid: either                      # owner | run_as | either
    exe_glob: "*/Steam/ubuntu12_32/steam"
    cmdline_globs: ["*/snap/steam/*"]  # first three words of the command line
    cgroup_globs: ["*snap.steam.*"]    # the process's cgroup path
  hold: steam                        # this shim HOLDS lock "steam" for the owner while its root apply is active
  held_by: steam                     # ... or: refuse while lock "steam" is held for this owner (by another shim's `hold`)
  message: "Steam is running ..."    # needs `process` or `held_by`; a shim with a lock may have no `steps` (lock-only)
steps:                               # the verbs below, in order; each may carry `when: {session: desktop|app}`
  - idmap_mount: {source: "...", target: "...", map: owner->run_as}
cleanup:                             # unmount | sync | remove, run in reverse when the session ends
  - unmount: {path: "..."}
audit: true                          # every apply and cleanup is logged (false is refused for a shim with root steps)
```

### Verbs (a fixed list; there is no shell verb and none can be added by a file)

| Verb | Level | What it does |
|---|---|---|
| `env` | user | `set` / `append` / `unset` variables of the session program. The start script applies them (NUL-separated records) just before `exec`ing Selkies. Reserved names (`DISPLAY`, `HOME`, `PATH`, `LD_*`, `EDY_RDP_*`, `SELKIES_*`, ...) are refused for every shim; the session-type names (`GDK_BACKEND`, `WAYLAND_DISPLAY`, ...) only for shipped ones |
| `xauth` | user | copy the X cookie (0600) where a snap profile allows it (`copy_to`), optionally `xhost +SI:localuser:` it, optionally export it as `XAUTHORITY` of the program |
| `wrapper` | user | run the program through `edy-rdp-selkies-shim wrap <id>`: find the binary, make its own profile once (`ensure_profile`), prepend arguments, give a snap its cookie copy |
| `profile_dir` | user, or root under `/mnt/` or with `group`/`acl_default` | make a folder with a mode; root form: group ownership and a default ACL |
| `link` | user | a symlink inside the run-as home |
| `copy` | user (root when copying from the owner's home) | one file, never following links |
| `sync` | user or root (`chown`) | copy listed sub-paths of a tree (no links followed, 4 GiB and 200,000 file caps); also a cleanup verb |
| `activation_env` | user | import DISPLAY/XAUTHORITY into the Separate account's user manager and D-Bus activation environment, with portal recovery. Done BEFORE the program or window manager starts (1.17.2 timing kept) |
| `desktop_override` | user | write a `.desktop` entry that shadows a system one **inside the Selkies session only** (`{runtime_dir}/edy-rdp-selkies-overrides[-app-ID]/applications`, prepended to `XDG_DATA_DIRS`) |
| `panel_launcher` | user | add a launcher id to the Selkies panel's `launchers = ...` line, keeping the user's own |
| `idmap_mount` | **root** | bind the owner's folder onto a path in the Separate account's home through an idmapped mount |
| `bind_ro` | **root** | the same, read-only, no id mapping |
| `steam_library` | **root** | register a shared library folder in both accounts' `libraryfolders.vdf` (with a backup) |

Cleanup verbs: `unmount` (root, undoes only what this session mounted), `sync` (copy back), `remove` (user, a file in the runtime dir or run-as home).

### Placeholders (the only ones)

`{owner_home}` `{run_home}` `{uid}` `{run_uid}` `{owner}` `{runtime_dir}` `{app_id}` `{display}`. Nothing else is substituted (no
environment, no `~`, no `$VAR`); a placeholder with no value in this session is an error, never an empty string.

## Application lifecycle (`lifecycle:`, 1.21.0)

A shim with `match.app` may describe how the application's session lives and ends. It is merged over every matching shim in (order, id)
order; a later key wins, launch arguments and variables accumulate. A shim may consist of a `lifecycle` alone.

```yaml
lifecycle:
  launch:
    args_append: ["--no-fork"]      # after the profile's own arguments (through the wrapper too); keeps a forking/handing-off program in the foreground
    env: {SOME_VAR: "1"}            # same deny list as the env verb
  end_when: last-window-closed      # process-group-exit (default) | last-window-closed | dbus-name-lost (+ dbus_name: org.x.App)
  on_end: close-popout              # close-popout (default) | keep-popout-with-message
  grace: 3                          # seconds the end condition must hold (0..300)
```

* `process-group-exit`: the session ends when the program exits (unchanged behaviour).
* `last-window-closed`: for programs that stay running in a tray or background after their window closes. The launcher's window tracker (X events, docs/APPS.md "Windows") counts the session's
  viewable top-level windows; the watcher wakes on its change events, there is no polling. The end is declared when a first window was seen and then none for
  `grace` seconds; a window coming back (a dialog) resets it; a display it cannot read never ends the session. Then the program's process group
  gets SIGTERM (SIGKILL after 5 s) and the unit stops. The launcher tells the broker (`app-ended`, docs/APPS.md) BEFORE the SIGTERM, so the pop-out closes at once, not after the program has exited.
* `dbus-name-lost`: for programs started through D-Bus single-instance activation (the launched process may exit at once, the instance lives on):
  ends when `dbus_name` had an owner on the session bus and has none for `grace` seconds. Needs `dbus_name`.
* The broker's `target-closed` event gets `why` = `last-window-closed` / `dbus-name-lost` (the launcher leaves the reason in
  `<runtime>/edy-rdp-selkies-app-<id>.end`, read once and validated), plus `keep: true` for `on_end: keep-popout-with-message`: the pop-out then
  shows the ended view instead of closing.
* Shipped: `virt-manager-lifecycle`. Candidates, not shipped: gnome-text-editor / ptyxis (D-Bus activation: `dbus-name-lost` with their
  application id), Steam (stays in the background: `last-window-closed`).

## Safety rules the engine enforces (and the tests prove)

1. **Paths.** Every path field has a list of allowed roots (`PATH_ROOTS` in `edy_rdp_shims.py`: the owner's home, the run-as home, the runtime
   dir, `/mnt/edy-rdp-shared`). The expanded path must be absolute, contain no `..`, `.` or empty component, and sit inside one of them.
   Another user's home is not a root. The check runs when the shim is loaded (a file that cannot satisfy it never loads) and again when it is applied.
2. **No symlinks.** Directories are opened component by component with `O_PATH|O_NOFOLLOW` from the root; files with `O_NOFOLLOW`. The mount is
   attached to that descriptor (new mount API), so a symlink swapped in after the check cannot redirect root.
3. **Privilege split.** User verbs run in the session's own account (the start script or the application launcher); root verbs run only in
   the one-shot unit `edy-rdp-selkies-shim@<tag>.service`. Each runner refuses the other's steps. The broker (root, tightly sandboxed)
   only validates and decides; its unit file is unchanged and it never mounts anything.
4. **Plan files.** The broker writes `<tag>.shims.json` (0600, root) and starts the unit; the unit re-derives the accounts from the tag and
   `/etc/edy-rdp/companions`, re-validates the plan against the loaded shims, and refuses anything else (a root verb for a This-login
   session, ids that do not match the tag, a loose file).
5. **Audit.** One log line per apply, failure and cleanup: shim id, application, session, uids, verb.
6. **Fail closed / skip and report.** See above.

## The Steam shims

Owner request: the Separate account's Steam must use the OWNER's Steam profile (login, settings, library), not a fresh one.

* `steam-companion-profile` (order 200, user toggle, default on): Separate account, application `steam` (the snap). Requires kernel
  >= 5.12, the owner's home on **ext4**, and the `steam:home` plug connected. It **idmap-mounts the owner's
  `~/snap/steam/common/.local/share/Steam` onto the same path in the Separate account's home**, mapping `owner -> run-as` (files of the owner
  appear as the Separate account's; writes by the Separate account land on disk as the owner's). One Steam per profile at a time, in both directions
  (next section): the launch is refused while a Steam of either account runs ("close it there first"). The mount is recorded per session; a second session of
  the same account shares it and the last one out unmounts. A mount whose id changed is not ours and is left alone.
* `steam-owner-lock` (order 190, lock-only, not user-toggleable, always on): matches the Steam snap in the owner's own **login**. It has no
  steps; it refuses that launch with "Steam is running in your Separate account; close it there first." while the lock `steam` is held.
* `steam-companion-profile-sync` (order 210, user toggle): the fallback, only where the mount cannot be made (older kernel, other file
  system). Under the same lock it copies `config` and `userdata` into the Separate account on start and back to the owner when the session
  ends. Not live: changes in the Separate account reach the owner at the end of the session.
* `steam-shared-library` (order 220, **off by default**, user toggle): `/mnt/edy-rdp-shared/<owner>/SteamLibrary`, group-owned by the owner,
  mode 2770, default ACL `group:rwx`, registered in `libraryfolders.vdf` of both accounts (a careful minimal VDF parser and writer; the first
  backup is kept as `libraryfolders.vdf.edy-rdp-backup`; a file that does not parse is left alone). **Game data is never moved.** Needs the
  `steam:removable-media` plug (the snap cannot see `/mnt` otherwise).

### The snap namespace (checked, 1.18.2)

A snap runs in its own mount namespace, created once by `snap-confine` and kept in `/run/snapd/ns/<snap>.mnt`. In snapd's
`cmd/snap-confine/mount-support.c` the new namespace first makes `/` recursively SHARED ("propagation events will be shared with the main
mount namespace"), binds the host directories (`/home` among them) into the scratch root and marks each non-bidirectional bind `MS_REC|MS_SLAVE`
("mount events will only propagate inwards"), and makes the old root under `/var/lib/snapd/hostfs` recursively slave. So the snap's `/home`
is a slave of the host's root mount (`master:1` in its mountinfo) and a mount made on the host later, under `/home`, appears inside the
namespace. Verified on edt1 against the live `steam.mnt`: a tmpfs, a new-API bind and a new-API idmapped bind mounted under `/home` after the
namespace existed were all visible inside it (the idmapped one with the mapped uid). No namespace discard or `nsenter` mount is needed, and
none is implemented (discarding it would kill a running Steam of any user). A `findmnt` taken inside the namespace AFTER the session ended
shows only `/home`, because the unmount propagates the same way: look while Steam is running.

```sh
edy-rdp-selkies-shim check --owner-uid <owner-uid> --exec steam --snap steam      # what the engine would do, changes nothing
sudo nsenter --mount=/run/snapd/ns/steam.mnt findmnt -R /home/<companion>/snap/steam/common/.local/share/Steam
```

## The command-line dry run

```
edy-rdp-selkies-shim list [--json]                  every loaded shim, its file and validation result
edy-rdp-selkies-shim check --owner-uid N [--run-uid M] [--session desktop|app] [--exec NAME] [--snap NAME] [--app-id ID]
                           [--enable ID] [--disable ID]
```

`check` loads the shims exactly as a session would, evaluates `match`, `requires` and `lock` for that owner, and prints for each matching
shim its state (`on`, `off`, `unavailable` with the reason, `locked`) and the steps it would run with each path expanded and its class
(user or root). It mounts, writes and starts nothing. Without `--run-uid` the Separate account is read from `/etc/edy-rdp/companions`.

## In the interface

* **Applications tab, application editor, section "Shims":** the shims that match the application as edited (the broker answers
  `shims`): a switch where the shim has `user_toggle`, "(always)" where it does not, and "not available: <reason>" or "in use: <message>"
  where it cannot apply. The choice is stored in the application profile (`shims: {id: true|false}`, `schema/app-profile.json`); the broker
  rejects an id that is not loaded or has no `user_toggle` (`bad-shim`).
* **Dependencies tab:** one row per shim file (shipped and administrator), valid or `SKIPPED: <why>`.
* **Self Tests:** "Shim files load and validate" (fails for a shipped shim that does not load, or a skipped administrator file).
* **Active Sessions:** the shims applied to each session ("Shims: x11-env, steam-companion-profile, ...").

## Adding a shim

1. Write `shims/<id>.yaml` (or `/etc/edy-rdp/shims.d/<id>.yaml` on one host) using only the verbs above.
2. `edy-rdp-selkies-shim list` must show it valid; `edy-rdp-selkies-shim check ...` shows what it would do.
3. A new verb is a code change: add it to `schema/shim.json` (a new `oneOf` branch), to `VERBS` / `PATH_ROOTS` / `step_class` in
   `edy_rdp_shims.py` and to the runner of its level in `edy_rdp_shim_run.py`, with tests in `tests/shims_test.py`.

## What changed in behaviour with 1.18.0

See the CHANGELOG. In short: the same environment, arguments, files and X11 helper calls as 1.17.2 in each of the four modes
(`tests/golden/modes.json`, captured from the 1.17.2 start script, is compared on every run); the Selkies-only desktop entries are
written per session instead of installed as static files; and a Selkies session now needs `python3-yaml`.

## The Steam lock, both directions

Two Steams on one profile corrupt it, so each side refuses while the other is up. Found on edt1 with 1.18.2: the lock was declared on the
companion shim only (a login launch matched no lock) and looked for `ubuntu12_32/steam`, which does not run while Steam is bootstrapping
(`steam.sh`, the runtime and the updater run first), so a second Steam started fine.

* **The hold (reliable signal).** The shims `steam-companion-profile` and `steam-companion-profile-sync` carry `lock.hold: steam`. The root unit
  writes `<secret>/shim-holds/steam.<owner uid>.<tag>.hold` (JSON, mode 0600, folder 0700, in the broker's root-only folder) after the plan
  is accepted and BEFORE the first step, and removes it in cleanup ONLY after `/proc/self/mountinfo` shows that none of the mounts the tag made is a mount point any more (not on an unmount's return code). If one is still mounted, or the unmount failed, cleanup logs an error naming the path, keeps the hold and the state file, and exits 1 (the unit's stop fails and the journal shows it); the next stop, or the next apply of that tag (which retries the unfinished cleanup first and is refused while it fails), releases the hold once the path is really unmounted. So the companion side holds the lock for as long as its
  mount is active, whether or not a Steam process exists yet. A failed apply cleans up and drops it; a refused apply never writes it; a
  reboot clears it (`/run`). If cleanup cannot rebuild its context the record stays, which is the safe side. Residual: a mount not made by this tag (a changed mount id) at the same path also keeps the hold until it is gone.
* **Who reads it.** `steam-owner-lock` (`lock.held_by: steam`, `runs_in: [login]`) is refused by the broker's start while a record exists for that
  owner. The reader (`Probe.holds`) trusts a record only if the folder and the file are regular (no symlink), owned by root (the broker's
  `secret_uid`), not accessible to group/other, small, and its content names the same lock and owner. A record a user could have written is ignored.
* **The process check (second signal, both directions).** `lock.process` matches ANY of `exe_glob`, `cmdline_globs`, `cgroup_globs`. The
  broker has no CAP_SYS_PTRACE, and `/proc/<pid>/exe` of another uid needs it, so the lock reads only what is world readable: the owner of
  `/proc/<pid>`, `cmdline` (first three words: `/bin/bash .../Steam/steam.sh`, `snap run steam`, `/snap/steam/N/...`) and `cgroup`
  (`snap.steam.*` scope of every process of the snap). The cgroup is the primary signal for the bootstrap. A command line that merely names the
  snap in its first three words (`vim ~/snap/steam/...`) also counts: the lock errs toward refusing. The companion shims use it with
  `uid: either`, so a Steam of the owner that is only bootstrapping blocks a companion launch.
* **Not coverable.** We cannot stop the owner from starting Steam on the PHYSICAL desktop while the Separate account's Steam runs: that launch does not go through
  us. The protection there is Steam's own single-instance behaviour plus our refusal when the Separate account launches (the process check above),
  and the owner's login launches through us are refused by the hold.
* Residual race: a launch checks the lock and a second one starts before the first's processes or hold exist. The apply serialises the
  companion side with a flock; the owner side has no equivalent beyond the check.
