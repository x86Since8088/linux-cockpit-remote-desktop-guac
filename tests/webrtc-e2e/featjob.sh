E=/tmp/claude-1000/e2e
: > /run/gwl-test/xev.log
ip netns exec gwl-cl runuser -u eddie -- env HOME=/home/eddie PATH=$PATH timeout 100 node $E/feat2.js 2>&1 | cut -c1-500 | tail -4
echo "xev: $(grep -ac ButtonPress /run/gwl-test/xev.log) ButtonPress, $(grep -ac KeyPress /run/gwl-test/xev.log) KeyPress, $(grep -ac MotionNotify /run/gwl-test/xev.log) MotionNotify"
ip netns exec gwl-ns runuser -u cptest -- env DISPLAY=:2 XAUTHORITY=/run/gwl-test/rt/1005/Xauthority xdpyinfo 2>/dev/null | grep dimensions
