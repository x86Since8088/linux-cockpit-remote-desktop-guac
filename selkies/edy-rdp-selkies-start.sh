#!/bin/bash
# SPDX-License-Identifier: BSD-3-Clause
#
# edy-rdp-selkies-start prepare|run|cleanup <uid>
#
# The three phases of one per-user Selkies session unit (edy-rdp-selkies@<uid>.service):
#   prepare  (ExecStartPre=+, root)  write the per-start random upstream password to
#            /run/edy-rdp-selkies-secret/<uid>.pw: owned by ROOT, group = the user's gid,
#            mode 0440, in a root-owned directory. Selkies reads it (group), the broker
#            reads it (owner), the user can neither replace nor rewrite it, and it is
#            never an argument, an environment variable or a log line.
#   run      (ExecStart, the user) exec Selkies in WebSocket mode on a UNIX socket in the
#            user's own 0700 runtime directory. Every feature v1 does not use is switched
#            OFF here, on the command line, so a changed Selkies default cannot switch one
#            back on. docs/SELKIES.md lists each flag and why.
#   cleanup  (ExecStopPost=+, root) remove the password file.
set -euo pipefail
umask 077

phase="${1:?usage: edy-rdp-selkies-start prepare|run|cleanup <uid>}"
uid="${2:?uid}"
[[ "$uid" =~ ^[0-9]+$ ]] || { echo "bad uid" >&2; exit 2; }
SECRET_DIR="${EDY_RDP_SELKIES_SECRET_DIR:-/run/edy-rdp-selkies-secret}"   # the override exists for the unit tests
pwfile="$SECRET_DIR/$uid.pw"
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
    command -v setfacl >/dev/null 2>&1 || { echo "setfacl (package acl) is required" >&2; exit 3; }
    install -d -m 0755 -o root -g root -- "$SECRET_DIR"
    tmp="$(mktemp -p "$SECRET_DIR" ".pw.XXXXXX")"
    head -c 36 /dev/urandom | base64 | tr -d '/+=\n' > "$tmp"
    chown root:root -- "$tmp"; chmod 0600 -- "$tmp"
    if ! setfacl -m "u:$uid:r--" -- "$tmp" || ! getfacl -cpn -- "$tmp" | grep -qx "user:$uid:r--"; then
        rm -f -- "$tmp"; echo "could not set the per-uid ACL on the password file" >&2; exit 3
    fi
    mv -f -- "$tmp" "$pwfile"
    ;;
  cleanup)
    rm -f -- "$pwfile"
    ;;
  run)
    uid_policy "$uid" || exit 2
    BIN="${EDY_RDP_SELKIES_BIN:-/opt/selkies/bin/selkies}"
    SESSION="${EDY_RDP_SELKIES_SESSION:-desktop}"
    [[ "$SESSION" =~ ^[A-Za-z0-9_./\ -]+$ ]] || { echo "bad EDY_RDP_SELKIES_SESSION" >&2; exit 2; }
    [[ -x "$BIN" ]] || { echo "selkies not installed ($BIN)" >&2; exit 3; }
    [[ -r "$pwfile" ]] || { echo "password file missing" >&2; exit 3; }
    rt="${XDG_RUNTIME_DIR:?}"
    if [[ "$SESSION" == desktop ]]; then sess=(--desktop); else sess=(--session "$SESSION"); fi
    exec "$BIN" session "${sess[@]}" \
      --mode=websockets --enable-dual-mode=false \
      --use-cpu=true --encoder=h264enc \
      --unix-socket="$rt/selkies.sock" \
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
