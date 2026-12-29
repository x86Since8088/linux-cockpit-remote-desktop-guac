# root job body: video over WebRTC with all other egress blocked (and counted) in BOTH namespaces before the browser starts
E=/tmp/claude-1000/e2e; SC=${SC:-rtc}
bash $E/reset.sh >/dev/null 2>&1
ip -n gwl-cl route replace default via 192.168.71.14; ip -n gwl-ns route replace default via 192.168.71.1
ip netns exec gwl-cl nft -f - <<'N' || exit 1
table inet gwl_egr {
  chain o {
    type filter hook output priority 10; policy accept;
    oifname "lo" accept
    ip daddr 192.168.71.14 accept
    meta nfproto ipv6 counter drop
    counter drop
  }
}
N
ip netns exec gwl-ns nft -f - <<'N' || exit 1
table inet gwl_egr {
  chain o {
    type filter hook output priority 10; policy accept;
    oifname "lo" accept
    ip daddr { 192.168.71.0/24, 10.251.79.1 } accept
    meta nfproto ipv6 counter drop
    counter drop
  }
}
N
rm -f /run/gwl-test/cap*.pcap; ip netns exec gwl-cl tcpdump -i any -nn -U -B 16384 -s 128 -Z root -w /run/gwl-test/cap.pcap 2>/run/gwl-test/cap.err & TP=$!
ip netns exec gwl-ns tcpdump -i any -nn -U -B 16384 -s 128 -Z root -w /run/gwl-test/cap-ns.pcap 2>/run/gwl-test/capns.err & TP2=$!; sleep 1
date +"start %T"
# control: the block is live before the browser starts
ip netns exec gwl-cl timeout 2 bash -c "echo x > /dev/udp/198.51.100.1/3478" 2>&1 | head -1; ip netns exec gwl-cl nft list chain inet gwl_egr o | grep -E "^\s*counter" | sed "s/^/control:/"; ip netns exec gwl-cl nft reset counters >/dev/null 2>&1; ip netns exec gwl-cl nft delete table inet gwl_egr
ip netns exec gwl-cl nft -f - <<'N' || exit 1
table inet gwl_egr {
  chain o {
    type filter hook output priority 10; policy accept;
    oifname "lo" accept
    ip daddr 192.168.71.14 accept
    meta nfproto ipv6 counter drop
    counter drop
  }
}
N

ip netns exec gwl-cl runuser -u eddie -- env HOME=/home/eddie PATH=$PATH NORESOLVE=${NORESOLVE:-} timeout 120 node $E/drv.js $SC 2>&1 | cut -c1-1500 | tail -1
kill -INT $TP $TP2; wait $TP $TP2 2>/dev/null; cat /run/gwl-test/cap.err | grep -v listening
c() { tcpdump -nn -Z root -r /run/gwl-test/$1 "${@:2}" 2>/dev/null | wc -l; }
echo "client netns: udp=$(c cap.pcap udp) udp-to/from-forwarder=$(c cap.pcap udp and host 192.168.71.14 and portrange 34900-34963) other-udp=$(c cap.pcap 'udp and not (host 192.168.71.14 and portrange 34900-34963)') dns=$(c cap.pcap port 53) outside-subnet=$(c cap.pcap 'ip and not net 192.168.71.0/24 and not net 127.0.0.0/8')"
echo "host netns: outside-local=$(c cap-ns.pcap 'ip and not net 192.168.71.0/24 and not net 127.0.0.0/8 and not host 10.251.79.1') dns=$(c cap-ns.pcap port 53) 3478=$(c cap-ns.pcap port 3478) udp-on-10.251.79.1=$(c cap-ns.pcap udp and host 10.251.79.1)"
echo "client drop counters:"; ip netns exec gwl-cl nft list chain inet gwl_egr o | grep counter
echo "host drop counters:"; ip netns exec gwl-ns nft list chain inet gwl_egr o | grep counter
ip netns exec gwl-cl nft delete table inet gwl_egr; ip netns exec gwl-ns nft delete table inet gwl_egr
ip -n gwl-cl route del default; ip -n gwl-ns route del default
bash $E/statusjob.sh
