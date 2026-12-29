# root job body: fresh session, audio measurement. MODE=after (tone once the private sink of THIS session exists) | none | before (tone before the session)
E=/tmp/claude-1000/e2e; RT=/run/gwl-test/rt/1005; MODE=${MODE:-after}
P="runuser -u cptest -- env XDG_RUNTIME_DIR=$RT pactl"
T="runuser -u cptest -- env XDG_RUNTIME_DIR=$RT"
tone() { systemctl stop gwl-tone 2>/dev/null; systemctl reset-failed gwl-tone 2>/dev/null; systemd-run --unit=gwl-tone --collect --quiet --uid=cptest -p NetworkNamespacePath=/run/netns/gwl-ns -E XDG_RUNTIME_DIR=$RT -E PULSE_SINK=edy_rdp_selkies_1005 -E HOME=/run/gwl-test/home /usr/bin/ffplay -loglevel error -nodisp -f lavfi -i "sine=frequency=440:sample_rate=48000"; }
systemctl stop gwl-tone 2>/dev/null; bash $E/reset.sh >/dev/null 2>&1
[ $MODE = orphan ] && { for i in $($P list short modules | awk '/sink_name=edy_rdp_selkies_1005/{print $1}'); do $P unload-module $i; done; }
[ $MODE = before ] || [ $MODE = orphan ] && { tone; sleep 2; }
echo "mode=$MODE sinks before connect: $($P list short sinks | awk '{print $2}' | tr '\n' ' ')"
( for i in $(seq 1 60); do $P list short sinks | grep -q edy_rdp_selkies_1005 && break; sleep 0.5; done; [ $MODE = after ] && { sleep 1; tone; }; [ $MODE = late ] && { sleep 18; tone; }
  sleep 7; [ $MODE = late ] && sleep 1; echo "during: sinks [$($P list short sinks | awk '{print $1":"$2":"$NF}' | tr '\n' ' ')] sink-inputs(id:sink) [$($P list short sink-inputs | awk '{print $1":"$2}' | tr '\n' ' ')]" > /run/gwl-test/aud.during ) &
ip netns exec gwl-cl runuser -u eddie -- env HOME=/home/eddie PATH=$PATH AUD_WAIT=${AUD_WAIT:-3000} timeout 100 node $E/aud.js 2>&1 | cut -c1-900 | tail -3
wait; cat /run/gwl-test/aud.during
journalctl -u gwl-sel-1005 --no-pager --since -80s | grep -c -i 'audio'
