E=/tmp/claude-1000/e2e
snap() { echo "$1: xev=$(pgrep -u cptest -x xev | tr '\n' ' ')ffplay=$(pgrep -u cptest -x ffplay | tr '\n' ' ')Xvfb=$(pgrep -u cptest -x Xvfb | tr '\n' ' ') mux-port-34900 sockets in the host netns: $(ip netns exec gwl-ns ss -ulnH | awk '{print $4}' | grep -c ':34900$')"; }
snap before
ip netns exec gwl-cl nft add table inet blk; ip netns exec gwl-cl nft add chain inet blk o '{ type filter hook output priority 0; }'; ip netns exec gwl-cl nft add rule inet blk o udp dport 34900-34963 drop
ip netns exec gwl-cl runuser -u eddie -- env HOME=/home/eddie PATH=$PATH timeout 110 node $E/fb.js 2>&1 | cut -c1-1300 | tail -4
ip netns exec gwl-cl nft delete table inet blk
sleep 8; snap after
runuser -u cptest -- python3 -I /run/gwl-test/rpc.py '{"op":"list"}' | python3 -c "import sys,json; d=json.load(sys.stdin); print('broker list transport:', [x.get('transport') for x in d['sessions']])"
ip netns exec gwl-ns python3 - <<'PY'
import sys; sys.path.insert(0, "/run/gwl-test")
import edy_rdp_webrtc as W
print("forwarder after the switch:", str(W.ctl_call({"op": "status"}, path="/run/gwl-wrtc/ctl.sock"))[:90])
PY
journalctl -u gwl-broker --no-pager -n 30 | grep -E "AUDIT event=(webrtc|switch)" | tail -4 | cut -c70-200
