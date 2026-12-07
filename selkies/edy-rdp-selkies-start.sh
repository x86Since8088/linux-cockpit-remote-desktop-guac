#!/bin/bash
# SPDX-License-Identifier: BSD-3-Clause
#
# edy-rdp-selkies-start prepare|run|cleanup|reap <uid>
#
# The phases of one per-user Selkies desktop (docs/SELKIES.md, "The per-session unit"). Since 1.13.0 the
# desktop is the USER unit edy-rdp-selkies.service in the user's own systemd user manager (user@<uid>),
# not a system unit, so root-only work cannot be an ExecStartPre=+ any more: the root broker calls
# `prepare` and `cleanup` itself, and the user unit calls `run` and `reap`.
#   prepare  (root, from the broker) write the per-start random upstream password to
#            /run/edy-rdp-selkies-secret/<uid>.pw: owned by ROOT, mode 0600, with a POSIX ACL entry
#            for that ONE uid (u:<uid>:r--), in a root-owned directory. Selkies reads it (ACL), the
#            broker reads it (owner), the user can neither replace nor rewrite it, and it is never an
#            argument, an environment variable or a log line. Also writes <uid>.env (0644, root, NOT a
#            secret): the three settings the user unit needs from .env (the user cannot read .env).
#   run      (the user, from edy-rdp-selkies.service) exec Selkies in WebSocket mode with --host: it
#            shares THIS login's runtime directory and buses (XDG_RUNTIME_DIR=/run/user/<uid>, the
#            real session bus) instead of starting a private bus, and listens on a UNIX socket in that
#            runtime directory. Every feature v1 does not use is switched OFF here, on the command
#            line, so a changed Selkies default cannot switch one back on. Audio (EDY_RDP_SELKIES_AUDIO=on,
#            the default) goes through a PRIVATE null sink edy_rdp_selkies_<uid> created in the user's
#            Pulse server: PULSE_SINK points everything the desktop launches at it and only its
#            .monitor is captured, so the host's speakers and default sink are never involved. If that
#            sink cannot be made, audio is off (never the default monitor).
#   reap     (the user, ExecStopPost) kill what the desktop started OUTSIDE the unit's cgroup
#            (snap apps and `systemd-run --user --scope` shells live in their own scopes), then unload
#            the private audio sink.
#   cleanup  (root, from the broker) remove the password and settings files.
#
# One-application sessions (docs/APPS.md, since 1.17.0) have the same four phases with an "-app" suffix and one more argument,
# the application id: prepare-app|run-app|cleanup-app|reap-app <uid> <app>. They run as the templated user unit
# edy-rdp-selkies-app@<app>.service, with their own socket, password, settings, private audio sink and instance file:
#   prepare-app <uid> <app> <audio on|off> <wm>   the validated profile JSON arrives on STDIN (never argv) and is stored root-owned, mode 0600,
#                                                 with an ACL entry for that one uid, beside the password: <uid>-app-<app>.{pw,env,json}
#   run-app     <uid> <app>                       `selkies session` with the launcher edy-rdp-selkies-app-exec as the session command
set -euo pipefail

phase="${1:?usage: edy-rdp-selkies-start prepare|run|cleanup|reap <uid>  |  prepare-app|run-app|cleanup-app|reap-app <uid> <app>}"
uid="${2:?uid}"
[[ "$uid" =~ ^[0-9]+$ ]] || { echo "bad uid" >&2; exit 2; }
app=""
case "$phase" in
  *-app)
    app="${3:?app id}"
    [[ "$app" =~ ^[a-z0-9][a-z0-9-]{0,47}$ ]] || { echo "bad app id" >&2; exit 2; } ;;
esac
SECRET_DIR="${EDY_RDP_SELKIES_SECRET_DIR:-/run/edy-rdp-selkies-secret}"   # the override exists for the unit tests
RUNTIME_ROOT="${EDY_RDP_SELKIES_RUNTIME_ROOT:-/run/user}"                 # likewise
tag="$uid"; SOCK_NAME=edy-rdp-selkies.sock; AUDIO_SINK="edy_rdp_selkies_$uid"
if [[ -n "$app" ]]; then tag="$uid-app-$app"; SOCK_NAME="edy-rdp-selkies-app-$app.sock"; AUDIO_SINK="edy_rdp_selkies_${uid}_app_$app"; fi
pwfile="$SECRET_DIR/$tag.pw"
envfile="$SECRET_DIR/$tag.env"
appfile="$SECRET_DIR/$tag.json"
RELAY_USER=edy-relay

# uid_policy UID - exit 2 with "denied" unless UID is a real login account.
uid_policy() {
    local u=$1 lo hi shell relay_uid
    lo="$(awk '$1=="UID_MIN"{print $2}' /etc/login.defs 2>/dev/null | tail -n1)"; lo="${lo:-1000}"
    hi="$(awk '$1=="UID_MAX"{print $2}' /etc/login.defs 2>/dev/null | tail -n1)"; hi="${hi:-60000}"
    [[ "$lo" =~ ^[0-9]+$ && "$hi" =~ ^[0-9]+$ ]] || { lo=1000; hi=60000; }
    if (( u == 0 || u < lo || u > hi )); then echo "denied: uid $u is outside the login range" >&2; return 2; fi
    relay_uid="$(id -u -- "$RELAY_USER" 2>/dev/null || true)"
    if [[ -n "$relay_uid" && "$u" == "$relay_uid" ]]; then echo "denied: uid $u is the relay account" >&2; return 2; fi
    shell="$(getent passwd -- "$u" | cut -d: -f7)" || shell=""
    getent passwd -- "$u" >/dev/null || { echo "denied: no such uid" >&2; return 2; }
    case "${shell##*/}" in nologin|false) echo "denied: uid $u has no login shell" >&2; return 2 ;; esac
    return 0
}

# audio_unload_stale - unload every module-null-sink of THIS uid's private sink (matched by its sink_name
# argument, exact token), best effort and bounded. Never touches any other module or the default sink.
audio_unload_stale() {
    command -v pactl >/dev/null 2>&1 || return 0
    local id name args
    while IFS=$'\t' read -r id name args; do
        [[ "$name" == module-null-sink ]] || continue
        case " $args " in *" sink_name=$AUDIO_SINK "*) timeout 5 pactl unload-module "$id" >/dev/null 2>&1 || true ;; esac
    done < <(timeout 5 pactl list short modules 2>/dev/null || true)
    return 0
}

# BEGIN pin_logoff_launcher
# pin_logoff_launcher - put the "Log off remote desktop" button on the panel. The panel's quick-launch buttons come from
# `launchers = id,id` in ~/.config/selkies-desktop/config (desktop-file ids, with or without .desktop; comma or space
# separated; empty by default). The SELKIES_DESKTOP_LAUNCHERS variable does NOT reach the panel (selkies session
# starts selkies-desktop with its own SELKIES_* set), so the config file is the mechanism. The user's own launchers
# are kept: the id is appended to an existing value, added as a new line if there is none, and left alone if already
# there. A value that is not a plain id list is replaced by just the Log off launcher. Runs before the panel starts
# (the panel holds config.lock while it runs); best effort, never fatal. ENV override: EDY_RDP_SELKIES_LOGOFF_ID.
pin_logoff_launcher() {
    local id="${EDY_RDP_SELKIES_LOGOFF_ID:-edy-rdp-selkies-logoff}"
    local dir="${XDG_CONFIG_HOME:-${HOME:-/nonexistent}/.config}/selkies-desktop" f tmp line val new tok have found=0
    f="$dir/config"
    mkdir -p -- "$dir" 2>/dev/null || return 0
    [[ -L "$f" ]] && return 0
    tmp="$dir/.config.new.$$"; ( umask 022; : > "$tmp" ) 2>/dev/null || return 0
    if [[ -f "$f" ]]; then
        while IFS= read -r line || [[ -n "$line" ]]; do
            if [[ "$line" =~ ^[[:space:]]*launchers[[:space:]]*=(.*)$ ]]; then
                found=1
                val="${BASH_REMATCH[1]}"
                val="${val#"${val%%[![:space:]]*}"}"; val="${val%"${val##*[![:space:]]}"}"
                new="$id"
                if [[ "$val" =~ ^[A-Za-z0-9._@+,[:space:]-]*$ ]]; then
                    have=0
                    for tok in ${val//,/ }; do [[ "${tok%.desktop}" == "$id" ]] && have=1; done
                    if (( have )); then new="$val"
                    elif [[ -n "${val//[, ]/}" ]]; then new="${val%"${val##*[![:space:],]}"},$id"; fi
                fi
                line="launchers = $new"
            fi
            printf '%s\n' "$line" >> "$tmp"
        done < "$f"
    fi
    (( found )) || printf 'launchers = %s\n' "$id" >> "$tmp"
    chmod 0644 -- "$tmp" 2>/dev/null || true
    mv -f -- "$tmp" "$f" 2>/dev/null || rm -f -- "$tmp"
    return 0
}
# END pin_logoff_launcher

# ---- X11 access for confined apps, and the activation environment of a COMPANION's user manager (1.17.1) ------------------
# Selkies starts Xvfb with `-auth $XDG_RUNTIME_DIR/Xauthority` (hard-coded: it ignores a preset XAUTHORITY, checked against
# 1.x) and gives every child XAUTHORITY=that. The snap `desktop`/`x11` AppArmor rules only allow /run/user/<uid>/.Xauthority,
# /run/user/<uid>/mutter/Xauthority and /run/user/<uid>/xauth_*; a snap app (LibreOffice, Audacity, ...) is therefore DENIED the
# cookie and cannot open the display. So, for every session (desktop and application, This login and companion):
#   * a private copy of the cookie is made as /run/user/<uid>/xauth_edy-rdp-selkies[-app-<id>] (0600, the user's own file; a name
#     of our own, never GDM's or the physical session's), removed again in `reap`;
#   * `xhost +SI:localuser:<user>` is added on that Xvfb (a private, -nolisten tcp display): the same trust as the cookie, but
#     it needs no file, so apps the desktop panel starts (which inherit the unreadable XAUTHORITY) connect too. Best effort:
#     xhost is in x11-xserver-utils;
#   * the application launcher (edy-rdp-selkies-app-exec) points XAUTHORITY at the copy for its own children.
# The helper runs in the background of the `run` phase (it needs the display number, known once Xvfb is up) and ends when the
# session process (this script's PID, kept by exec) is gone.
is_companion() {                                 # the uid is some user's companion account (/etc/edy-rdp/companions: "<uid> <companion-uid> <name>")
    [[ -r "${EDY_RDP_COMPANIONS_FILE:-/etc/edy-rdp/companions}" ]] || return 1
    awk -v u="$uid" '$2==u{f=1} END{exit f?0:1}' "${EDY_RDP_COMPANIONS_FILE:-/etc/edy-rdp/companions}"
}
x11_suffix() { if [[ -n "$app" ]]; then printf -- '-app-%s' "$app"; fi; }
PROC_ROOT="${EDY_RDP_SELKIES_PROC:-/proc}"       # the override exists for the unit tests
proc_environ() {                                 # $1 = a /proc/<pid> dir -> its environment, one NAME=value per line. Silent and false when it is
    # not readable: a process of our uid can still refuse (non-dumpable, snap-confine, sandbox, exited meanwhile). The error is the SHELL's
    # own ("line N: /proc/<pid>/environ: Permission denied" is printed by the failed `<` redirection, BEFORE a later `2>/dev/null` on the
    # command applies), so the test and the redirections are done in a group whose stderr is closed first.
    [[ -O "$1" && -r "$1/environ" ]] || return 1
    { tr '\0' '\n' < "$1/environ"; } 2>/dev/null
}
x11_find_display() {                             # DISPLAY of a process of THIS unit run (they carry EDY_RDP_SELKIES_INVOCATION)
    local want="EDY_RDP_SELKIES_INVOCATION=${INVOCATION_ID:-}" d envs v
    [[ -n "${INVOCATION_ID:-}" ]] || return 1
    for d in "$PROC_ROOT"/[0-9]*; do
        envs="$(proc_environ "$d")" || continue
        grep -qxF -- "$want" <<< "$envs" || continue
        v="$(grep -m1 '^DISPLAY=:' <<< "$envs")" || continue
        printf '%s\n' "${v#DISPLAY=}"; return 0
    done
    return 1
}
ACT_VARS="DISPLAY XAUTHORITY XDG_SESSION_TYPE GDK_BACKEND QT_QPA_PLATFORM"
x11_apply_activation_env() {                     # $1 DISPLAY $2 XAUTHORITY: what D-Bus/systemd-activated services of THIS user manager get
    # Each command is bounded (a hung bus must not block the start): after 5 s a warning and on.
    ( export DISPLAY="$1" XAUTHORITY="$2" XDG_SESSION_TYPE=x11 GDK_BACKEND=x11 QT_QPA_PLATFORM=xcb
      timeout 5 systemctl --user import-environment $ACT_VARS >/dev/null 2>&1 \
          || echo "edy-rdp-selkies-start: systemctl --user import-environment failed or timed out (continuing)" >&2
      timeout 5 dbus-update-activation-environment --systemd $ACT_VARS >/dev/null 2>&1 \
          || echo "edy-rdp-selkies-start: dbus-update-activation-environment failed or timed out (continuing)" >&2 )
}
portal_recover() {                               # COMPANION user manager only: a portal stuck from an earlier attempt (it started with no DISPLAY)
    # xdg-desktop-portal-gtk failed with "cannot open display:" and xdg-desktop-portal then waits its 120 s activation timeout for it.
    # Reset what failed and stop xdg-desktop-portal(-gtk), so the NEXT call re-activates them with the environment imported right after.
    local u st stuck=0
    for u in xdg-desktop-portal-gtk.service xdg-desktop-portal.service; do
        st="$(timeout 5 systemctl --user show -p ActiveState --value "$u" 2>/dev/null)" || st=""
        case "$st" in failed|activating) stuck=1 ;; esac
    done
    (( stuck )) || return 0
    timeout 5 systemctl --user reset-failed xdg-desktop-portal-gtk.service xdg-desktop-portal.service >/dev/null 2>&1 || true
    timeout 10 systemctl --user stop xdg-desktop-portal.service xdg-desktop-portal-gtk.service >/dev/null 2>&1 \
        || echo "edy-rdp-selkies-start: could not stop a stuck xdg-desktop-portal (continuing)" >&2
    return 0
}
x11_record() {                                   # $1 DISPLAY $2 XAUTHORITY: the record `reap` and the "desktop wins" test read
    local rt="$RUNTIME_ROOT/$uid"
    ( umask 077; printf 'DISPLAY=%s\nXAUTHORITY=%s\n' "$1" "$2" > "$rt/edy-rdp-selkies-x11$(x11_suffix)" ) 2>/dev/null || true
}
x11_activate() {                                 # $1 DISPLAY $2 XAUTHORITY: COMPANION only, SYNCHRONOUS (returns after both commands did)
    # The companion's user manager exists only for Selkies, so its activated services (xdg-desktop-portal(-gtk), the gnome-terminal
    # server, ...) may get the Selkies display. ONE DISPLAY fits: the desktop's if it runs, else the newest application's (a portal
    # dialog of another application may then open on the other display). Never done for THIS LOGIN.
    is_companion || return 0
    x11_record "$1" "$2"
    if [[ -n "$app" && -f "$RUNTIME_ROOT/$uid/edy-rdp-selkies-x11" ]]; then return 0; fi
    portal_recover
    x11_apply_activation_env "$1" "$2"
}
x11_clear_activation_env() {
    systemctl --user unset-environment $ACT_VARS >/dev/null 2>&1 || true
    dbus-update-activation-environment DISPLAY= XAUTHORITY= >/dev/null 2>&1 || true
}
x11_session() {                                  # $1 = PID of the session process; runs in the background of `run`
    local sp=$1 rt="$RUNTIME_ROOT/$uid" suf disp i=0 wait="${EDY_RDP_SELKIES_X11_WAIT:-120}" cookie copy rec user
    suf="$(x11_suffix)"
    copy="$rt/xauth_edy-rdp-selkies$suf"; rec="$rt/edy-rdp-selkies-x11$suf"
    while :; do
        disp="$(x11_find_display)" && break
        i=$((i+1)); (( i <= wait * 5 )) || return 0
        { [[ -z "$sp" ]] || kill -0 "$sp" 2>/dev/null; } || return 0
        sleep 0.2
    done
    cookie="${EDY_RDP_SELKIES_XAUTH_SRC:-$rt/Xauthority}"
    if [[ -r "$cookie" ]]; then
        ( umask 077; cp -f -- "$cookie" "$copy.new" && mv -f -- "$copy.new" "$copy" ) 2>/dev/null || rm -f -- "$copy.new"
    fi
    # The companion's activation environment comes FIRST (before the xhost grant, which can take seconds): a desktop application
    # started from the panel asks the portal as soon as it runs. An APPLICATION session does it earlier still, in the launcher
    # (phase x11-activate-app, before the window manager and the program start), so the helper leaves it alone there.
    if [[ -z "$app" ]]; then x11_activate "$disp" "$copy"; else x11_record "$disp" "$copy"; fi
    user="$(id -un 2>/dev/null)" || user=""
    if [[ -n "$user" ]] && command -v xhost >/dev/null 2>&1; then
        DISPLAY="$disp" XAUTHORITY="$cookie" timeout 10 xhost "+SI:localuser:$user" >/dev/null 2>&1 \
            || echo "edy-rdp-selkies: xhost grant failed (snap apps may not reach the display)" >&2
    fi
}
x11_reap() {                                     # ExecStopPost, as the user: remove the copy and the record; hand the activation env on
    local rt="$RUNTIME_ROOT/$uid" suf disp cur next
    suf="$(x11_suffix)"
    disp="$(sed -n 's/^DISPLAY=//p' "$rt/edy-rdp-selkies-x11$suf" 2>/dev/null | head -n1)"
    rm -f -- "$rt/xauth_edy-rdp-selkies$suf" "$rt/xauth_edy-rdp-selkies$suf.new" "$rt/edy-rdp-selkies-x11$suf"
    is_companion || return 0
    cur="$(systemctl --user show-environment 2>/dev/null | sed -n 's/^DISPLAY=//p' | head -n1)"
    [[ -n "$disp" && "$cur" == "$disp" ]] || return 0           # the activation environment is another session's: leave it
    next="$rt/edy-rdp-selkies-x11"
    [[ -f "$next" ]] || next="$(ls -t -- "$rt"/edy-rdp-selkies-x11-app-* 2>/dev/null | head -n1)"
    if [[ -n "$next" && -f "$next" ]]; then
        x11_apply_activation_env "$(sed -n 's/^DISPLAY=//p' "$next" | head -n1)" "$(sed -n 's/^XAUTHORITY=//p' "$next" | head -n1)"
    else x11_clear_activation_env; fi
}

case "$phase" in
  prepare|prepare-app)
    uid_policy "$uid" || exit 2
    audio="${EDY_RDP_SELKIES_AUDIO:-on}"                       # strict, before anything is written
    wm=selkies
    if [[ -n "$app" ]]; then audio="${4:-$audio}"; wm="${5:-selkies}"; fi
    [[ "$audio" == on || "$audio" == off ]] || { echo "bad EDY_RDP_SELKIES_AUDIO (on|off)" >&2; exit 2; }
    [[ "$wm" == selkies || "$wm" == openbox || "$wm" == matchbox ]] || { echo "bad window manager" >&2; exit 2; }
    umask 077
    command -v setfacl >/dev/null 2>&1 || { echo "setfacl (package acl) is required" >&2; exit 3; }
    install -d -m 0755 -o root -g root -- "$SECRET_DIR"
    tmp="$(mktemp -p "$SECRET_DIR" ".pw.XXXXXX")"
    head -c 36 /dev/urandom | base64 | tr -d '/+=\n' > "$tmp"
    chown root:root -- "$tmp"; chmod 0600 -- "$tmp"
    if ! setfacl -m "u:$uid:r--" -- "$tmp" || ! getfacl -cpn -- "$tmp" | grep -qx "user:$uid:r--"; then
        rm -f -- "$tmp"; echo "could not set the per-uid ACL on the password file" >&2; exit 3
    fi
    mv -f -- "$tmp" "$pwfile"
    if [[ -n "$app" ]]; then
        # the profile, validated by the broker, arrives on stdin: never on a command line. Root-owned, 0600, readable by this ONE uid.
        tmp="$(mktemp -p "$SECRET_DIR" ".app.XXXXXX")"
        head -c 65536 > "$tmp"
        chown root:root -- "$tmp"; chmod 0600 -- "$tmp"
        if [[ ! -s "$tmp" ]] || ! setfacl -m "u:$uid:r--" -- "$tmp" || ! getfacl -cpn -- "$tmp" | grep -qx "user:$uid:r--"; then
            rm -f -- "$tmp" "$pwfile"; echo "could not store the application profile" >&2; exit 3
        fi
        mv -f -- "$tmp" "$appfile"
    fi
    # The user unit cannot read .env: hand it the three non-secret settings it needs. Values are
    # validated here (no quote, backslash or newline can reach an EnvironmentFile line).
    bin="${EDY_RDP_SELKIES_BIN:-/opt/selkies/bin/selkies}"
    sess="${EDY_RDP_SELKIES_SESSION:-desktop}"
    [[ "$bin" =~ ^/[A-Za-z0-9_./+-]+$ ]] || { echo "bad EDY_RDP_SELKIES_BIN" >&2; exit 2; }
    [[ "$sess" =~ ^[A-Za-z0-9_./\ -]+$ ]] || { echo "bad EDY_RDP_SELKIES_SESSION" >&2; exit 2; }
    tmp="$(mktemp -p "$SECRET_DIR" ".env.XXXXXX")"
    printf 'EDY_RDP_SELKIES_BIN="%s"\nEDY_RDP_SELKIES_SESSION="%s"\nEDY_RDP_SELKIES_AUDIO="%s"\n' "$bin" "$sess" "$audio" > "$tmp"
    [[ -z "$app" ]] || printf 'EDY_RDP_SELKIES_APP_WM="%s"\n' "$wm" >> "$tmp"
    chown root:root -- "$tmp"; chmod 0644 -- "$tmp"
    mv -f -- "$tmp" "$envfile"
    ;;
  cleanup|cleanup-app)
    rm -f -- "$pwfile" "$envfile" "$appfile"
    ;;
  x11-session|x11-session-app)
    # the background helper of `run` (and the unit tests' entry): args after the uid [app]: the session PID
    if [[ -n "$app" ]]; then x11_session "${4:-}"; else x11_session "${3:-}"; fi
    ;;
  x11-activate|x11-activate-app)
    # SYNCHRONOUS, run by the application launcher (edy-rdp-selkies-app-exec) once Xvfb is up and BEFORE it starts the window manager
    # or the program, with DISPLAY and XAUTHORITY of the session in its environment. Companion only (a no-op for This login).
    [[ -n "${DISPLAY:-}" ]] || exit 0
    x11_activate "$DISPLAY" "${XAUTHORITY:-}"
    ;;
  reap|reap-app)
    # Runs as the user in ExecStopPost, after the unit's cgroup was killed. Everything the desktop
    # started carries EDY_RDP_SELKIES_INVOCATION=<this unit run's id> in its environment; the
    # ones that escaped the cgroup (snap scopes, systemd-run --scope shells) are found by it.
    # Best effort: a program that scrubs its environment (snap-confine does for some variables)
    # is not found, and a dbus-activated service (it gets the user manager's environment) is not ours.
    audio_unload_stale                                          # the private sink goes with the desktop (best effort)
    x11_reap || true
    inv="${INVOCATION_ID:-}"
    [[ -n "$inv" ]] || exit 0
    want="EDY_RDP_SELKIES_INVOCATION=$inv"
    self=$$
    kill_matching() {
        local sig=$1 d p
        for d in "$PROC_ROOT"/[0-9]*; do
            p=${d#"$PROC_ROOT"/}
            [[ "$p" != "$self" && "$p" != "$PPID" ]] || continue
            if proc_environ "$d" | grep -qxF -- "$want"; then kill "-$sig" "$p" 2>/dev/null || true; fi
        done
    }
    kill_matching TERM
    sleep 2
    kill_matching KILL
    ;;
  run|run-app)
    uid_policy "$uid" || exit 2
    [[ "$(id -u)" == "$uid" ]] || { echo "must run as uid $uid" >&2; exit 2; }
    BIN="${EDY_RDP_SELKIES_BIN:-/opt/selkies/bin/selkies}"
    SESSION="${EDY_RDP_SELKIES_SESSION:-desktop}"
    AUDIO="${EDY_RDP_SELKIES_AUDIO:-on}"
    [[ "$SESSION" =~ ^[A-Za-z0-9_./\ -]+$ ]] || { echo "bad EDY_RDP_SELKIES_SESSION" >&2; exit 2; }
    [[ "$AUDIO" == on || "$AUDIO" == off ]] || { echo "bad EDY_RDP_SELKIES_AUDIO (on|off)" >&2; exit 2; }
    [[ -x "$BIN" ]] || { echo "selkies not installed ($BIN)" >&2; exit 3; }
    [[ -r "$pwfile" ]] || { echo "password file missing" >&2; exit 3; }
    [[ -z "$app" || -r "$appfile" ]] || { echo "application profile missing" >&2; exit 3; }
    # THE USER'S OWN LOGIN SESSION: the real runtime directory and the real session bus, so snap
    # tracking, systemd user scopes, portals and D-Bus activation work. Anything else is refused.
    rt="${XDG_RUNTIME_DIR:?}"
    [[ "$rt" == "$RUNTIME_ROOT/$uid" ]] || { echo "XDG_RUNTIME_DIR is $rt, not the user's $RUNTIME_ROOT/$uid (not started by the user manager?)" >&2; exit 3; }
    [[ -S "$rt/bus" ]] || { echo "no user session bus at $rt/bus" >&2; exit 3; }
    export DBUS_SESSION_BUS_ADDRESS="unix:path=$rt/bus"
    # The user manager's environment may carry the DISPLAY of the user's local desktop: nothing started
    # here may open on it. (Selkies sets its own DISPLAY; a stray WAYLAND_DISPLAY would win over it.)
    unset DISPLAY WAYLAND_DISPLAY XAUTHORITY SESSION_MANAGER XDG_SESSION_ID XDG_SESSION_PATH XDG_SESSION_CLASS \
          XDG_SESSION_TYPE XDG_SESSION_DESKTOP XDG_CURRENT_DESKTOP XDG_VTNR XDG_SEAT DESKTOP_SESSION GDMSESSION \
          GNOME_SETUP_DISPLAY GNOME_DESKTOP_SESSION_ID
    export EDY_RDP_SELKIES_INVOCATION="${INVOCATION_ID:-}"      # lets `reap` find what escaped the cgroup
    # X11 ONLY. The user's runtime directory also holds the PHYSICAL GNOME session's wayland-0 socket, and
    # libwayland falls back to that default name when WAYLAND_DISPLAY is unset, so a GTK4/libadwaita app
    # (Ptyxis, Resources) would open on the host's monitor. Force every toolkit to X11. `selkies session` does NOT
    # pass WAYLAND_DISPLAY through to the desktop (selkies-desktop has none; GDK_BACKEND and XDG_SESSION_TYPE do
    # survive), so the toolkit variables plus DISABLE_WAYLAND are what keep apps on X11. The WAYLAND_DISPLAY sentinel
    # below (a path that is never a socket) is kept: harmless, and it protects raw libwayland clients if Selkies changes.
    # DISABLE_WAYLAND: the snapcraft gnome/kde desktop-launch (snap apps such as LibreOffice) defaults wdisplay=wayland-0,
    # finds $XDG_RUNTIME_DIR/../wayland-0 and exports GDK_BACKEND=wayland, QT_QPA_PLATFORM=wayland-egl and
    # WAYLAND_DISPLAY=wayland-0, overriding the X11 settings; it skips all of that when DISABLE_WAYLAND is non-empty.
    export DISABLE_WAYLAND=1
    export GDK_BACKEND=x11 QT_QPA_PLATFORM=xcb SDL_VIDEODRIVER=x11 MOZ_ENABLE_WAYLAND=0 \
           ELECTRON_OZONE_PLATFORM_HINT=x11 CLUTTER_BACKEND=x11 XDG_SESSION_TYPE=x11
    # PORTALS. THIS LOGIN: NO DESKTOP PORTALS (desktop and single-application phases alike). The user manager is the user's
    # REAL one and has no DISPLAY of ours, so D-Bus activating xdg-desktop-portal-gtk fails ("cannot open display:") and a GTK app
    # then waits for its portal calls to time out (gnome-calculator took >25 s to show a window: "Cannot get portal
    # org.freedesktop.host.portal.Registry/Inhibit version: Timeout was reached"). GTK4 gdk_display_should_use_portal() (gdk/gdk.c)
    # returns FALSE for GDK_DEBUG=no-portals BEFORE it probes the portal or registers the app id with
    # org.freedesktop.host.portal.Registry; the value is APPENDED to any GDK_DEBUG already set. GTK_USE_PORTAL=0 is the GTK3
    # switch; GIO_USE_PORTALS (gio/gportalsupport.c) only turns portals ON when it starts with "1" outside a sandbox, so "0" pins
    # GLib's own portal use (GNetworkMonitor, GProxyResolver, GAppInfo) off.
    # ADW_DISABLE_PORTAL=1: libadwaita (GNOME apps: gnome-calculator, Ptyxis) reads the Settings portal itself (AdwSettingsImplPortal),
    # which GDK's no-portals does not cover; adw_settings_impl_portal_new() returns before it creates the org.freedesktop.portal.Desktop
    # proxy when adw_get_disable_portal() is true (libadwaita src/adw-settings-impl.c: g_getenv ("ADW_DISABLE_PORTAL") with first char '1').
    # Do NOT "fix" This login by importing DISPLAY into the user manager (systemctl --user set-environment /
    # dbus-update-activation-environment): that would point the portals and every other activated service of the user's REAL
    # session at the Selkies display.
    # COMPANION: its user manager exists only for Selkies, so there the display IS imported (x11_session, in the background, once
    # Xvfb is up) and the portals keep working (the snap file chooser goes through the portal): no no-portals variables.
    if ! is_companion; then
        export GDK_DEBUG="${GDK_DEBUG:+$GDK_DEBUG,}no-portals" GTK_USE_PORTAL=0 GIO_USE_PORTALS=0 ADW_DISABLE_PORTAL=1
    fi
    # cookie copy for snap apps + xhost grant + (companion) activation environment: needs the display number, so it runs beside
    # Selkies. `exec` below keeps this PID, which the helper watches.
    "${BASH_SOURCE[0]}" "x11-session${app:+-app}" "$uid" ${app:+"$app"} "$$" </dev/null >/dev/null 2>&1 &
    disown 2>/dev/null || true
    nowl="$rt/edy-rdp-selkies-no-wayland"
    rm -rf -- "$nowl"; : > "$nowl"                              # a regular empty file: connect() on it fails
    export WAYLAND_DISPLAY="$nowl"
    # The "Log off remote desktop" entry lives in a data dir ONLY this desktop sees (never in /usr/share/applications).
    export XDG_DATA_DIRS="${EDY_RDP_SELKIES_DATA_DIR:-/usr/share/edy-rdp/selkies-desktop}:${XDG_DATA_DIRS:-/usr/local/share:/usr/share}"
    sock="$rt/$SOCK_NAME"
    rm -f -- "$sock"                                            # a stale socket of a crashed run
    if [[ -n "$app" ]]; then
        # One application alone. The session command is the launcher (a plain path and the id: Selkies splits the string like a shell).
        # '--desktop=false|locked' keeps the panel off even when the user's saved choice in ~/.config/selkies-wm/session says "desktop"
        # (that file belongs to the desktop session and is never written here); '--wm-maximize=true|locked' keeps the window
        # filling the stream. --app-restart=false is NOT enough to stop Selkies restarting an exited command: the launcher stops
        # this unit itself when the application exits. Another window manager (openbox, matchbox) is started by the launcher, so
        # Selkies' own is not asked for; one that is not installed falls back to Selkies' own.
        WM="${EDY_RDP_SELKIES_APP_WM:-selkies}"
        case "$WM" in
          openbox) command -v openbox >/dev/null 2>&1 || WM=selkies ;;
          matchbox) command -v matchbox-window-manager >/dev/null 2>&1 || WM=selkies ;;
          selkies) ;;
          *) WM=selkies ;;
        esac
        export EDY_RDP_SELKIES_APP_WM="$WM" EDY_RDP_SELKIES_APP_FILE="$appfile"
        sess=(--session "${EDY_RDP_SELKIES_APP_EXEC:-${0%/*}/edy-rdp-selkies-app-exec} $app" '--desktop=false|locked' --session-switch=false --app-restart=false)
        if [[ "$WM" == selkies ]]; then sess+=(--wm '--wm-maximize=true|locked'); fi
    elif [[ "$SESSION" == desktop ]]; then sess=(--desktop); else sess=(--session "$SESSION"); fi
    # Audio: a private null sink in the user's Pulse server; ONLY its monitor is ever captured. On any
    # failure audio stays off. The default sink / default monitor / a physical device are never used.
    audio_args=(--audio-enabled=false)
    if [[ "$AUDIO" == on ]]; then
        if ! command -v pactl >/dev/null 2>&1; then
            echo "edy-rdp-selkies: audio off: pactl not found" >&2
        elif ! timeout 5 pactl info >/dev/null 2>&1; then
            echo "edy-rdp-selkies: audio off: no sound server answers" >&2
        else
            audio_unload_stale
            if timeout 5 pactl load-module module-null-sink "sink_name=$AUDIO_SINK" \
                   "sink_properties=device.description=Remote_desktop_(Selkies)" >/dev/null 2>&1; then
                export PULSE_SINK="$AUDIO_SINK"
                audio_args=(--audio-enabled=true --audio-on-start=true "--audio-device-name=$AUDIO_SINK.monitor")
            else
                echo "edy-rdp-selkies: audio off: could not create the private sink $AUDIO_SINK" >&2
            fi
        fi
    fi
    [[ -n "$app" ]] || pin_logoff_launcher || true
    exec "$BIN" session --host "${sess[@]}" \
      --mode=websockets --enable-dual-mode=false \
      --use-cpu=true --encoder=h264enc \
      --unix-socket="$sock" \
      --enable-basic-auth=true --basic-auth-user=edy --basic-auth-password-file="$pwfile" \
      --enable-resize=true --enable-clipboard=true \
      "${audio_args[@]}" --microphone-enabled=false \
      --webcam-enabled=false --gamepad-enabled=false --uinput-gamepad=false --publish-input-devices=false \
      --printing-enabled=false --file-transfers=none \
      --command-enabled=false \
      --enable-sharing=false --enable-collab=false --enable-shared=false \
      --enable-player2=false --enable-player3=false --enable-player4=false \
      --second-screen=false --pelorus=false --enable-metrics-http=false \
      --ui-show-sidebar=false --ui-show-core-buttons=false --ui-show-logo=false \
      --ui-sidebar-show-files=false --ui-sidebar-show-apps=false --ui-sidebar-show-sharing=false \
      --ui-sidebar-show-gamepads=false --ui-sidebar-show-webcam=false --ui-sidebar-show-audio-settings=false
    ;;
  *) echo "unknown phase $phase" >&2; exit 2 ;;
esac
