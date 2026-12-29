#!/bin/bash
RT=/run/gwl-test/rt/1005
XP=$(pgrep -f "Xvfb.*gwl-test/rt" | head -1)
D=$(ip netns exec gwl-ns ss -xlpH 2>/dev/null | grep "pid=$XP," | sed -n 's#.*/tmp/.X11-unix/X\([0-9]*\) .*#\1#p' | head -1)
systemctl stop gwl-apps 2>/dev/null; systemctl reset-failed gwl-apps 2>/dev/null
: > /run/gwl-test/xev.log; chown cptest /run/gwl-test/xev.log
cat > /run/gwl-test/apps-run.sh <<EOS
#!/bin/bash
export DISPLAY=:$D XAUTHORITY=$RT/Xauthority HOME=/run/gwl-test/home
ffplay -loglevel error -noborder -x 640 -y 360 -left 20 -top 20 -f lavfi -i testsrc2=size=640x360:rate=30 &
sleep 1
xev -geometry 300x200+700+20 > /run/gwl-test/xev.log 2>&1 &
sleep 1
xdotool search --name "Event Tester" windowfocus 2>/dev/null
wait
EOS
chmod 0755 /run/gwl-test/apps-run.sh
systemd-run --unit=gwl-apps --collect --quiet --uid=cptest -p NetworkNamespacePath=/run/netns/gwl-ns /run/gwl-test/apps-run.sh
sleep 3
ip netns exec gwl-ns runuser -u cptest -- env DISPLAY=:$D XAUTHORITY=$RT/Xauthority xdotool search --name "Event Tester" getwindowgeometry --shell > /run/gwl-test/xevgeo 2>&1; chmod 0644 /run/gwl-test/xevgeo
echo "DISPLAY :$D; xev=$(pgrep -u cptest -x xev | tr '\n' ' ') ffplay=$(pgrep -u cptest -x ffplay | tr '\n' ' ')"
