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
#            secret): the two settings the user unit needs from .env (the user cannot read .env).
#   run      (the user, from edy-rdp-selkies.service) exec Selkies in WebSocket mode with --host: it
#            shares THIS login's runtime directory and buses (XDG_RUNTIME_DIR=/run/user/<uid>, the
#            real session bus) instead of starting a private bus, and listens on a UNIX socket in that
#            runtime directory. Every feature v1 does not use is switched OFF here, on the command
#            line, so a changed Selkies default cannot switch one back on.
#   reap     (the user, ExecStopPost) kill what the desktop started OUTSIDE the unit's cgroup
#            (snap apps and `systemd-run --user --scope` shells live in their own scopes).
#   cleanup  (root, from the broker) remove the password and settings files.
set -euo pipefail

phase="${1:?usage: edy-rdp-selkies-start prepare|run|cleanup|reap <uid>}"
uid="${2:?uid}"
[[ "$uid" =~ ^[0-9]+$ ]] || { echo "bad uid" >&2; exit 2; }
SECRET_DIR="${EDY_RDP_SELKIES_SECRET_DIR:-/run/edy-rdp-selkies-secret}"   # the override exists for the unit tests
RUNTIME_ROOT="${EDY_RDP_SELKIES_RUNTIME_ROOT:-/run/user}"                 # likewise
pwfile="$SECRET_DIR/$uid.pw"
envfile="$SECRET_DIR/$uid.env"
SOCK_NAME=edy-rdp-selkies.sock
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

case "$phase" in
  prepare)
    uid_policy "$uid" || exit 2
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
    # The user unit cannot read .env: hand it the two non-secret settings it needs. Values are
    # validated here (no quote, backslash or newline can reach an EnvironmentFile line).
    bin="${EDY_RDP_SELKIES_BIN:-/opt/selkies/bin/selkies}"
    sess="${EDY_RDP_SELKIES_SESSION:-desktop}"
    [[ "$bin" =~ ^/[A-Za-z0-9_./+-]+$ ]] || { echo "bad EDY_RDP_SELKIES_BIN" >&2; exit 2; }
    [[ "$sess" =~ ^[A-Za-z0-9_./\ -]+$ ]] || { echo "bad EDY_RDP_SELKIES_SESSION" >&2; exit 2; }
    tmp="$(mktemp -p "$SECRET_DIR" ".env.XXXXXX")"
    printf 'EDY_RDP_SELKIES_BIN="%s"\nEDY_RDP_SELKIES_SESSION="%s"\n' "$bin" "$sess" > "$tmp"
    chown root:root -- "$tmp"; chmod 0644 -- "$tmp"
    mv -f -- "$tmp" "$envfile"
    ;;
  cleanup)
    rm -f -- "$pwfile" "$envfile"
    ;;
  reap)
    # Runs as the user in ExecStopPost, after the unit's cgroup was killed. Everything the desktop
    # started carries EDY_RDP_SELKIES_INVOCATION=<this unit run's id> in its environment; the
    # ones that escaped the cgroup (snap scopes, systemd-run --scope shells) are found by it.
    # Best effort: a program that scrubs its environment (snap-confine does for some variables)
    # is not found, and a dbus-activated service (it gets the user manager's environment) is not ours.
    inv="${INVOCATION_ID:-}"
    [[ -n "$inv" ]] || exit 0
    want="EDY_RDP_SELKIES_INVOCATION=$inv"
    self=$$
    kill_matching() {
        local sig=$1 d p
        for d in /proc/[0-9]*; do
            p=${d#/proc/}
            [[ "$p" != "$self" && "$p" != "$PPID" ]] || continue
            [[ -O "$d" ]] || continue
            if tr '\0' '\n' < "$d/environ" 2>/dev/null | grep -qxF -- "$want"; then kill "-$sig" "$p" 2>/dev/null || true; fi
        done
    }
    kill_matching TERM
    sleep 2
    kill_matching KILL
    ;;
  run)
    uid_policy "$uid" || exit 2
    [[ "$(id -u)" == "$uid" ]] || { echo "must run as uid $uid" >&2; exit 2; }
    BIN="${EDY_RDP_SELKIES_BIN:-/opt/selkies/bin/selkies}"
    SESSION="${EDY_RDP_SELKIES_SESSION:-desktop}"
    [[ "$SESSION" =~ ^[A-Za-z0-9_./\ -]+$ ]] || { echo "bad EDY_RDP_SELKIES_SESSION" >&2; exit 2; }
    [[ -x "$BIN" ]] || { echo "selkies not installed ($BIN)" >&2; exit 3; }
    [[ -r "$pwfile" ]] || { echo "password file missing" >&2; exit 3; }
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
    sock="$rt/$SOCK_NAME"
    rm -f -- "$sock"                                            # a stale socket of a crashed run
    if [[ "$SESSION" == desktop ]]; then sess=(--desktop); else sess=(--session "$SESSION"); fi
    exec "$BIN" session --host "${sess[@]}" \
      --mode=websockets --enable-dual-mode=false \
      --use-cpu=true --encoder=h264enc \
      --unix-socket="$sock" \
      --enable-basic-auth=true --basic-auth-user=edy --basic-auth-password-file="$pwfile" \
      --enable-resize=true --enable-clipboard=true \
      --audio-enabled=false --microphone-enabled=false \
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
