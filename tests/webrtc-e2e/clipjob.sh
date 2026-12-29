RT=/run/gwl-test/rt/1005; E=/tmp/claude-1000/e2e
install -m 0644 $E/clip.py /run/gwl-test/clip.py
SETC() { systemctl stop gwl-clip 2>/dev/null; systemctl reset-failed gwl-clip 2>/dev/null; systemd-run --unit=gwl-clip --collect --quiet --uid=cptest -p NetworkNamespacePath=/run/netns/gwl-ns -E DISPLAY=:2 -E XAUTHORITY=$RT/Xauthority -E HOME=/run/gwl-test/home /usr/bin/python3 /run/gwl-test/clip.py set "$1" 100; }
GETC() { systemctl stop gwl-clip 2>/dev/null; ip netns exec gwl-ns runuser -u cptest -- env DISPLAY=:2 XAUTHORITY=$RT/Xauthority HOME=/run/gwl-test/home python3 /run/gwl-test/clip.py get; }
( sleep 9; SETC "FROM-DESKTOP-ÄÖü-91c2"; sleep 12; echo "server clipboard after the paste: $(GETC)"; sleep 2; SETC "@big2500"; sleep 14; SETC "SHOULD-NOT-ARRIVE-3" ) &
ip netns exec gwl-cl runuser -u eddie -- env HOME=/home/eddie PATH=$PATH timeout 170 node $E/clip.js ${1:-rtc} 2>&1 | cut -c1-600 | tail -10
wait
