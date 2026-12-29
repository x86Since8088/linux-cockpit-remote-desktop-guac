#!/bin/bash
set -uo pipefail
SRC=/tmp/claude-1000/guac-webrtc-local; E=/tmp/claude-1000/e2e; P=/run/gwl-test/payload
for u in gwl-broker gwl-proxy gwl-bus gwl-fwd; do systemctl stop $u 2>/dev/null; systemctl reset-failed $u 2>/dev/null; done
rm -rf $P; install -d -m 0755 $P /run/gwl-test/secret /run/gwl-test/state /run/gwl-test/web /run/gwl-test/rt
for d in selkies shims webrtc selkies-web schema; do cp -r $SRC/$d $P/$d; done
cp $SRC/selkies-client.js $SRC/selkies-ui.js $SRC/sessionform.js $P/
cp $P/selkies/edy-rdp-selkies-start.sh $P/selkies/edy-rdp-selkies-start; chmod 0755 $P/selkies/edy-rdp-selkies-start $P/selkies/edy-rdp-selkies-shim.py $P/selkies/edy-rdp-selkies-app-exec.py
find $P -name __pycache__ -prune -exec rm -rf {} +; chmod -R go+rX $P
cp $E/web/page.html /run/gwl-test/web/; install -m 0644 $E/proxy.py /run/gwl-test/proxy.py; install -m 0644 $E/rpc.py /run/gwl-test/rpc.py
install -m 0644 -o cptest $E/cert.pem /run/gwl-test/cert.pem; install -m 0600 -o cptest $E/key.pem /run/gwl-test/key.pem
install -m 0755 $E/broker_run.py /run/gwl-test/broker_run.py
install -m 0755 $SRC/webrtc/edy_rdp_webrtc_fwd.py $SRC/webrtc/edy_rdp_webrtc.py /run/gwl-test/
install -d -m 0700 -o cptest -g cptest /run/gwl-test/rt/1005 /run/gwl-test/home
# the production forwarder unit's sandbox directives (User= replaced by the throwaway account: the real static account is not created by a test)
props=()
while IFS= read -r l; do case "$l" in ""|\#*|\[*|ExecStart=*|Environment=*|EnvironmentFile=*|Restart*|RuntimeDirectory=*|Requires=*|After=*|Description=*|WantedBy=*|IPAddressDeny=*|IPAddressAllow=*|CapabilityBoundingSet=*|AmbientCapabilities=*|User=*|Group=*) ;; *) props+=(-p "$l");; esac; done < $SRC/systemd/edy-rdp-webrtc-fwd.service.in
props+=(-p CapabilityBoundingSet= -p IPAddressDeny=any -p "IPAddressAllow=10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10" -p RuntimeDirectory=gwl-wrtc -p RuntimeDirectoryMode=0700 -p User=cptest -p Group=cptest)
systemd-run --unit=gwl-fwd --collect --quiet -p NetworkNamespacePath=/run/netns/gwl-ns "${props[@]}" -p Environment=PYTHONDONTWRITEBYTECODE=1 -p Environment=EDY_RDP_WEBRTC_LISTEN_ADDRS=192.168.71.14 /usr/bin/python3 /run/gwl-test/edy_rdp_webrtc_fwd.py --log-level info
rm -f /run/gwl-test/rt/1005/bus
systemd-run --unit=gwl-bus --collect --quiet --uid=cptest -p NetworkNamespacePath=/run/netns/gwl-ns /usr/bin/dbus-daemon --session --address=unix:path=/run/gwl-test/rt/1005/bus --nofork --nopidfile
sleep 1
systemd-run --unit=gwl-broker --collect --quiet -p Nice=5 -E E2E_TTL=${E2E_TTL:-3600} -E E2E_AUDIO=${E2E_AUDIO:-on} /usr/bin/python3 -I /run/gwl-test/broker_run.py
systemd-run --unit=gwl-proxy --collect --quiet /usr/sbin/ip netns exec gwl-ns runuser -u cptest -- /usr/bin/python3 -I /run/gwl-test/proxy.py 192.168.71.14 8081
sleep 2; systemctl is-active gwl-fwd gwl-bus gwl-broker gwl-proxy | tr '\n' ' '
