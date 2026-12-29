# root job body: SRC= NS= PPS= WHEN=before -> flood first, then a NEW browser connects while it runs
E=/tmp/claude-1000/e2e
install -m 0644 $E/flood.py $E/st.py /run/gwl-test/
ip -n gwl-cl addr add 192.168.71.2/24 dev gwl-c 2>/dev/null
PORT=$(ip netns exec gwl-ns python3 -I /run/gwl-test/st.py port); echo "port=$PORT"
echo "before:"; ip netns exec gwl-ns python3 -I /run/gwl-test/st.py
ip netns exec gwl-ns timeout 45 tcpdump -i any -nn -Z root -U -w /run/gwl-test/junk.pcap udp and dst host 10.251.79.1 >/dev/null 2>&1 & TP=$!
ip netns exec gwl-cl runuser -u nobody -- python3 -I /run/gwl-test/flood.py ${SRC:-192.168.71.2} $PORT ${NS:-1} ${PPS:-5000} ${FSECS:-30} > /run/gwl-test/flood.out 2>&1 & FP=$!
sleep 3
T=$(date +%s.%N)
ip netns exec gwl-cl runuser -u eddie -- env HOME=/home/eddie PATH=$PATH timeout 60 node $E/drv.js rtc 2>&1 | tail -3 | grep -o -E '^t\+[0-9.]+|"conn":"[a-z]+"|"fd":[0-9]+|"toasts":\[[^]]{0,40}|^ERR.{0,200}' | sort -u | tr '\n' ' '; echo
wait $FP; cat /run/gwl-test/flood.out
kill -INT $TP 2>/dev/null; wait $TP 2>/dev/null
echo "datagrams carrying the junk marker that reached Selkies' address: $(tcpdump -nn -Z root -A -r /run/gwl-test/junk.pcap 2>/dev/null | grep -c GWLJUNK) of $(tcpdump -nn -Z root -r /run/gwl-test/junk.pcap 2>/dev/null | wc -l) total"
echo "after:"; ip netns exec gwl-ns python3 -I /run/gwl-test/st.py
ip -n gwl-cl addr del 192.168.71.2/24 dev gwl-c
