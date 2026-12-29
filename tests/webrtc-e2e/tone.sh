RT=/run/gwl-test/rt/1005
systemctl stop gwl-tone 2>/dev/null; systemctl reset-failed gwl-tone 2>/dev/null
systemd-run --unit=gwl-tone --collect --quiet --uid=cptest -p NetworkNamespacePath=/run/netns/gwl-ns -E XDG_RUNTIME_DIR=$RT -E PULSE_SINK=edy_rdp_selkies_1005 -E HOME=/run/gwl-test/home /usr/bin/ffplay -loglevel error -nodisp -f lavfi -i "sine=frequency=440:sample_rate=48000"
sleep 2; runuser -u cptest -- env XDG_RUNTIME_DIR=$RT pactl list short sinks | cut -c1-100; runuser -u cptest -- env XDG_RUNTIME_DIR=$RT pactl list short sink-inputs | cut -c1-100
