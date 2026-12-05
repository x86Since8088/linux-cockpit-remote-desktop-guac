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
SECRET_DIR=/run/edy-rdp-selkies-secret
pwfile="$SECRET_DIR/$uid.pw"

case "$phase" in
  prepare)
    gid="$(id -g -- "$uid")" || { echo "no such uid $uid" >&2; exit 2; }
    install -d -m 0755 -o root -g root -- "$SECRET_DIR"
    tmp="$(mktemp -p "$SECRET_DIR" ".pw.XXXXXX")"
    head -c 36 /dev/urandom | base64 | tr -d '/+=\n' > "$tmp"
    chown "root:$gid" -- "$tmp"; chmod 0440 -- "$tmp"
    mv -f -- "$tmp" "$pwfile"
    ;;
  cleanup)
    rm -f -- "$pwfile"
    ;;
  run)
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
