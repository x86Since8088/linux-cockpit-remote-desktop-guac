#!/bin/bash
RT=/run/gwl-test/rt/1005
systemctl stop gwl-sel-1005 gwl-tone gwl-pwp gwl-wp gwl-pw 2>/dev/null
for p in $(pgrep -u cptest -x 'pipewire|wireplumber|pipewire-pulse'); do tr '\0' '\n' < /proc/$p/environ 2>/dev/null | grep -qx "XDG_RUNTIME_DIR=$RT" && kill $p; done
sleep 2; rm -rf $RT/pulse $RT/pipewire-0 $RT/pipewire-0-manager $RT/pipewire-0.lock $RT/pipewire-0-manager.lock
for u in gwl-pw gwl-wp gwl-pwp gwl-tone; do systemctl reset-failed $u 2>/dev/null; done
COMMON="--collect --quiet --uid=cptest -p NetworkNamespacePath=/run/netns/gwl-ns -E XDG_RUNTIME_DIR=$RT -E DBUS_SESSION_BUS_ADDRESS=unix:path=$RT/bus -E HOME=/run/gwl-test/home -E XDG_CONFIG_HOME=/run/gwl-test/home/.config -E XDG_STATE_HOME=/run/gwl-test/home/.state -E XDG_CACHE_HOME=/run/gwl-test/home/.cache"
systemd-run --unit=gwl-pw $COMMON /usr/bin/pipewire; sleep 2
systemd-run --unit=gwl-wp $COMMON /usr/bin/wireplumber; sleep 2
systemd-run --unit=gwl-pwp $COMMON /usr/bin/pipewire-pulse; sleep 2
systemctl is-active gwl-pw gwl-wp gwl-pwp | tr '\n' ' '
runuser -u cptest -- env XDG_RUNTIME_DIR=$RT pactl info 2>&1 | head -1
