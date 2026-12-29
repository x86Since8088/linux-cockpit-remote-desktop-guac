#!/bin/bash
# usage: rundrv.sh SCENARIO [script]  (root job body): driver as eddie in the client netns, with a capture of EVERYTHING that netns sees
SC=${1:-rtc}; JS=${2:-drv.js}; E=/tmp/claude-1000/e2e
rm -f /run/gwl-test/cap.pcap; ip netns exec gwl-cl tcpdump -i any -nn -w /run/gwl-test/cap.pcap >/dev/null 2>&1 &
TP=$!; sleep 0.5
ip netns exec gwl-cl runuser -u eddie -- env HOME=/home/eddie PATH=$PATH timeout 170 node $E/$JS $SC 2>&1 | cut -c1-2500 | tail -22
kill $TP 2>/dev/null; sleep 0.3
echo "udp packets: $(tcpdump -nn -r /run/gwl-test/cap.pcap udp 2>/dev/null | wc -l); packets outside 192.168.71.0/24 (arp excluded): $(tcpdump -nn -r /run/gwl-test/cap.pcap 'not net 192.168.71.0/24 and not arp and not ip6' 2>/dev/null | wc -l)"
