#!/usr/bin/env bash
# A private Selkies server for the Firefox harness: an application session with content.py, the flags of
# selkies/edy-rdp-selkies-start.sh run-app, a throwaway HOME and runtime dir, a unix socket only.
#   server.sh DIR [extra selkies flags...]      (HX_APP_CMD overrides the application)
set -eu
D="$1"; shift; HERE="$(cd -- "$(dirname -- "$0")" && pwd)"
mkdir -p -m 0700 "$D/run" "$D/home"
unset DISPLAY WAYLAND_DISPLAY XAUTHORITY SESSION_MANAGER DBUS_SESSION_BUS_ADDRESS XDG_CURRENT_DESKTOP DESKTOP_SESSION
export HOME="$D/home" XDG_RUNTIME_DIR="$D/run"
cd "$D"
exec "${SELKIES_BIN:-/opt/selkies/bin/selkies}" session --runtime-dir "$D/run" \
  --session "${HX_APP_CMD:-/usr/bin/python3 $HERE/content.py}" '--desktop=false|locked' --session-switch=false --app-restart=false \
  --wm '--wm-maximize=true|locked' --mode=websockets --enable-dual-mode=false \
  --use-cpu=true --encoder=h264enc,h265enc,vp8enc,vp9enc,av1enc,jpeg \
  --unix-socket="$D/s.sock" --enable-basic-auth=false \
  --enable-resize=true --enable-clipboard=true --audio-enabled=false --microphone-enabled=false \
  --webcam-enabled=false --gamepad-enabled=false --uinput-gamepad=false --publish-input-devices=false \
  --printing-enabled=false --file-transfers=none --command-enabled=false \
  --enable-sharing=false --enable-collab=false --enable-shared=false \
  --enable-player2=false --enable-player3=false --enable-player4=false \
  --second-screen=false --pelorus=false --enable-metrics-http=false \
  --ui-show-sidebar=true --ui-show-core-buttons=false --ui-show-logo=false \
  --ui-sidebar-show-files=false --ui-sidebar-show-apps=false --ui-sidebar-show-sharing=false \
  --ui-sidebar-show-gamepads=false --ui-sidebar-show-webcam=false --ui-sidebar-show-audio-settings=false "$@"
