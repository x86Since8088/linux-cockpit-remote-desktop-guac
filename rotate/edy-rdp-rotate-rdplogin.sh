#!/usr/bin/env bash
# edy-rdp-rotate-rdplogin — auto-rotate the 3390 "Remote Login" greeter door
# credential (username "rdplogin"). Run by edy-rdp-rotate-rdplogin.timer as root.
#
# The 3390 system daemon loads its RDP credential only at process start
# (KNOWN_ISSUES I15), so applying a new key requires restarting the daemon, which
# drops any live 3390 session. To avoid tearing down an in-progress greeter mid-use
# AND to avoid a window where credentials.ini holds a key the running daemon has not
# loaded (new connects would fail NLA), we ROTATE ONLY WHEN 3390 IS IDLE; the daily
# timer simply rotates on the next idle run. The browser fetches the current key from
# credentials.ini on each connect, so rotation is transparent to clients.
#
# The restart also makes the daemon forget every remote session's handover helper
# (gnome-remote-desktop-handover.service in that user's manager). The helper does not
# recover by itself (KNOWN_ISSUES I130), so it is restarted here once the daemon has
# re-created that session's handover object.
set -Eeuo pipefail

DOOR_USER="${EDY_RDP_DOOR_USER:-rdplogin}"

# Skip if a greeter connection is established (the FreeRDP3 bridge -> grd 3390, or a
# native client). A restart would drop it; wait for the next timer fire.
if ss -tnH state established 2>/dev/null | grep -q ':3390 '; then
  logger -t edy-rdp-rotate "3390 busy (established session); deferring rdplogin rotation"
  exit 0
fi

newkey="$(head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 20)"
if [ "${#newkey}" -lt 16 ]; then
  logger -t edy-rdp-rotate "ERROR: failed to generate a strong key"; exit 1
fi

# Run systemctl in a user's own manager. stdin is closed so it cannot eat our input.
user_systemctl() {
  local user="$1" uid="$2"; shift 2
  timeout 15 runuser -u "$user" -- env XDG_RUNTIME_DIR="/run/user/$uid" \
    DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus" \
    systemctl --user "$@" </dev/null >/dev/null 2>&1
}

# Restart one user's handover helper. Only that unit: never the session, gnome-shell
# or the user's own gnome-remote-desktop.service.
restart_handover_helper() {
  local sid="$1" user="$2" uid="$3" unit=gnome-remote-desktop-handover.service
  if ! user_systemctl "$user" "$uid" is-active --quiet "$unit"; then
    logger -t edy-rdp-rotate "handover: $user session $sid: $unit is not active; left alone"
    return 0
  fi
  if user_systemctl "$user" "$uid" restart "$unit"; then
    logger -t edy-rdp-rotate "handover: $user session $sid: restarted $unit"
  else
    logger -t edy-rdp-rotate "ERROR: handover: $user session $sid: could not restart $unit"
  fi
}

# For every running remote graphical session: wait (about 20 s in total, shared by all
# of them) for the restarted daemon to publish its handover object, then restart that
# user's helper so it registers again.
restore_handovers() {
  local list sid rest props key val remote class type state uid user
  local objects start tries entry
  local -a pending=() waiting=()
  local -A done_uid=()

  if ! list="$(timeout 10 loginctl list-sessions --no-legend 2>/dev/null)"; then
    logger -t edy-rdp-rotate "ERROR: handover: cannot list sessions; no helper restarted"
    return 0
  fi
  while read -r sid rest; do
    [[ "$sid" =~ ^[A-Za-z0-9]+$ ]] || continue
    props="$(timeout 10 loginctl show-session "$sid" \
      -p Remote -p Class -p Type -p State -p User -p Name 2>/dev/null </dev/null)" || continue
    remote='' class='' type='' state='' uid='' user=''
    while IFS='=' read -r key val; do
      case "$key" in
        Remote) remote="$val" ;;
        Class) class="$val" ;;
        Type) type="$val" ;;
        State) state="$val" ;;
        User) uid="$val" ;;
        Name) user="$val" ;;
      esac
    done <<<"$props"
    [[ "$remote" == yes && "$class" == user ]] || continue
    [[ "$type" == wayland || "$type" == x11 ]] || continue
    [[ "$state" == active || "$state" == online ]] || continue
    [[ "$uid" =~ ^[0-9]+$ && -n "$user" ]] || continue
    pending+=("$sid $uid $user")
  done <<<"$list"

  start=$SECONDS
  for ((tries = 0; tries < 20 && ${#pending[@]} > 0; tries++)); do
    (( tries == 0 )) || sleep 1
    objects="$(timeout 5 busctl --system call org.gnome.RemoteDesktop \
      /org/gnome/RemoteDesktop/Rdp/Handovers \
      org.freedesktop.DBus.ObjectManager GetManagedObjects 2>/dev/null </dev/null)" || objects=''
    waiting=()
    for entry in "${pending[@]}"; do
      read -r sid uid user <<<"$entry"
      # the closing quote keeps session1 from matching session10
      if [[ "$objects" == *"\"/org/gnome/RemoteDesktop/Rdp/Handovers/session${sid}\""* ]]; then
        # one helper per user manager, however many sessions the user has
        [[ -n "${done_uid[$uid]:-}" ]] || restart_handover_helper "$sid" "$user" "$uid"
        done_uid[$uid]=1
      else
        waiting+=("$entry")
      fi
    done
    pending=("${waiting[@]}")
    (( SECONDS - start < 20 )) || break
  done
  for entry in "${pending[@]}"; do
    read -r sid uid user <<<"$entry"
    logger -t edy-rdp-rotate "handover: $user session $sid: no handover object appeared; helper not restarted"
  done
}

# set the new door credential, then restart the 3390 daemon so it loads it.
# The key goes in on stdin, never argv: grdctl --system re-runs itself through
# pkexec, which writes the whole command line to the journal. Needs grdctl >= 47
# (older ones only take argv, and are refused rather than leaking the key).
if ! printf '%s\n' "$newkey" | grdctl --system rdp set-credentials "$DOOR_USER" >/dev/null 2>&1; then
  logger -t edy-rdp-rotate "ERROR: grdctl could not set the door credential (gnome-remote-desktop >= 47 needed); not rotated"
  exit 1
fi
grdctl --system rdp enable >/dev/null 2>&1 || true
systemctl try-restart gnome-remote-desktop.service

# never log the key itself; length only
logger -t edy-rdp-rotate "rotated 3390 ${DOOR_USER} door credential (len ${#newkey}); daemon restarted"

restore_handovers || logger -t edy-rdp-rotate "ERROR: handover: restore step failed"
