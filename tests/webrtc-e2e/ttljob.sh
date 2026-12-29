E=/tmp/claude-1000/e2e
( sleep 45; systemctl restart gwl-fwd; echo "forwarder restarted at +45 s: $(date +%T)" ) &
ip netns exec gwl-cl runuser -u eddie -- env HOME=/home/eddie PATH=$PATH timeout 150 node $E/ttl.js rtc 110 2>&1 | tail -2 | cut -c1-1500
wait
journalctl -u gwl-broker --no-pager -n 60 | grep -E "AUDIT event=webrtc" | cut -c70-170 | sort | uniq -c
