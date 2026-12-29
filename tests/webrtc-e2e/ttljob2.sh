E=/tmp/claude-1000/e2e
ip netns exec gwl-cl runuser -u eddie -- env HOME=/home/eddie PATH=$PATH timeout 150 node $E/ttl.js rtc 100 2>&1 | tail -1 | cut -c1-1300
