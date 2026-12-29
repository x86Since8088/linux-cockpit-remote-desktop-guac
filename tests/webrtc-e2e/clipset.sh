RT=/run/gwl-test/rt/1005
install -m 0644 /tmp/claude-1000/e2e/clip.py /run/gwl-test/clip.py
for u in gwl-clip; do systemctl stop $u 2>/dev/null; systemctl reset-failed $u 2>/dev/null; done
(sleep 7; systemd-run --unit=gwl-clip --collect --quiet --uid=cptest -p NetworkNamespacePath=/run/netns/gwl-ns -E DISPLAY=:2 -E XAUTHORITY=$RT/Xauthority -E HOME=/run/gwl-test/home /usr/bin/python3 /run/gwl-test/clip.py set "${CLIPTEXT:-@big2500}" 100) &
