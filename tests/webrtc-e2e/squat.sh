RJ=/home/eddie/.claude/skills/root-job-runner/scripts/rj
cat > /run/gwl-test/squat.py <<'PY'
import socket, time
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind(("10.251.79.1", 34900)); s.settimeout(1)
got = 0; end = time.time() + 35
while time.time() < end:
    try: s.recvfrom(100); got += 1
    except socket.timeout: pass
open("/tmp/gwl-squat-got", "w").write(str(got))
PY
systemctl stop gwl-squat 2>/dev/null; systemctl reset-failed gwl-squat 2>/dev/null
systemd-run --unit=gwl-squat --collect --quiet --uid=nobody -p NetworkNamespacePath=/run/netns/gwl-ns -p PrivateTmp=no /usr/bin/python3 /run/gwl-test/squat.py
sleep 1
echo "squatter holds 34900 as uid nobody: $(ip netns exec gwl-ns ss -ulnpH | grep -c ':34900 ')"
# direct send straight at a Selkies port from a non-forwarder uid (bound to the host-only address, as an attacker would)
cat > /run/gwl-test/atk.py <<'PY'
import socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind(("10.251.79.1", 0))
try: s.sendto(b"forged", ("10.251.79.1", 34901)); print("SEND-ACCEPTED")
except PermissionError: print("SEND-REFUSED (EPERM from the output rule)")
PY
echo "attacker (uid nobody) -> 10.251.79.1:34901: $(ip netns exec gwl-ns runuser -u nobody -- python3 /run/gwl-test/atk.py)"
