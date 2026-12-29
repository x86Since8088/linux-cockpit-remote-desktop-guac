# restart ONLY the harness broker with the given permit TTL
systemctl stop gwl-broker 2>/dev/null; systemctl reset-failed gwl-broker 2>/dev/null
systemd-run --unit=gwl-broker --collect --quiet -p Nice=5 -E E2E_TTL=${E2E_TTL:-3600} -E E2E_AUDIO=on /usr/bin/python3 -I /run/gwl-test/broker_run.py; sleep 2; echo "broker $(systemctl is-active gwl-broker) ttl=${E2E_TTL:-3600}"
