#!/usr/bin/env bash
#
# tests/webrtc_nft_test.sh - the kernel half of the WebRTC transport's UDP guard (hardening/edy-rdp-webrtc.nft + webrtc/edy-rdp-webrtc-net.sh).
# Non-root. The HOST's firewall and interfaces are never read or written: everything runs inside a throwaway unprivileged user+network
# namespace (`unshare -rn`) that vanishes with it, and the real webrtc/edy-rdp-webrtc-net.sh creates the real dummy interface there.
#
# What it proves, with datagrams:
#   * forwarder -> Selkies (10.251.79.1 -> 10.251.79.1 over lo, in the range) is delivered;
#   * any other source to 10.251.79.1 in the range is dropped (a local user, another address);
#   * a datagram to a listed forwarder address in the range is delivered; to an UNLISTED local address in the range it is dropped (a Selkies
#     that bound an interface it should have ignored is unreachable);
#   * the same ports outside the range, and the same addresses on other ports, are not touched (the table drops only its own range);
#   * the guard is closed BEFORE the interface exists and with an EMPTY address list (fail closed);
#   * `stop` removes both the table and the interface; a second `start` is idempotent.
# Exit 0 pass, 77 skip (no unprivileged namespaces / no nft), 1 fail.
set -uo pipefail
SRC="$(cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")/.." && pwd)"
SELF="$SRC/tests/webrtc_nft_test.sh"

staged() {   # a DESTDIR install places the pieces, an upgrade is idempotent, --verify is clean of them, --uninstall removes every one
    local T out bad=0 f
    T="$(mktemp -d)"; trap 'rm -rf -- "$T"' RETURN
    install -d -m 0755 -- "$T/src" "$T/root"
    tar -C "$SRC" --exclude=.git --exclude=.env --exclude=__pycache__ --exclude=venv --exclude=venv.env -cf - . | tar -C "$T/src" -xf -
    out="$(DESTDIR="$T/root" "$T/src/install.sh" --with-units 2>&1)" || { echo "staged install failed:"; tail -n 8 <<<"$out"; return 1; }
    out="$(DESTDIR="$T/root" "$T/src/install.sh" --with-units 2>&1)" || { echo "second (upgrade) install failed:"; tail -n 8 <<<"$out"; return 1; }
    cmp -s "$T/root/etc/nftables.d/edy-rdp-webrtc.nft" "$SRC/hardening/edy-rdp-webrtc.nft" || { echo "nft file not placed identically"; bad=1; }
    for f in edy-rdp-webrtc-net.service edy-rdp-webrtc-fwd.service; do
        u="$(find "$T/root" -name "$f" | head -1)"
        [[ -n "$u" ]] || { echo "unit $f not placed"; bad=1; continue; }
        grep -q '@[A-Z_]*@' <(grep -v '^#' "$u") && { echo "unrendered placeholder in $f"; bad=1; }
        grep -q "WantedBy" "$u" || { echo "$f has no [Install]"; bad=1; }
    done
    for f in edy-rdp-webrtc-fwd edy-rdp-webrtc-net edy_rdp_webrtc.py; do
        [[ -L "$(find "$T/root" -name "$f" | head -1)" ]] || { echo "libexec link $f missing"; bad=1; }
    done
    grep -q "ExecStart=.*edy-rdp-webrtc-fwd" "$(find "$T/root" -name edy-rdp-webrtc-fwd.service | head -1)" || { echo "fwd ExecStart wrong"; bad=1; }
    out="$(DESTDIR="$T/root" "$T/src/install.sh" --verify 2>&1)"; grep -i webrtc <<<"$out" | grep -qiE 'fail|missing|dangl' && { echo "--verify complains about the WebRTC files"; bad=1; }
    out="$(DESTDIR="$T/root" "$T/src/install.sh" --uninstall 2>&1)" || { echo "staged uninstall failed:"; tail -n 8 <<<"$out"; return 1; }
    left="$(find "$T/root" -name '*webrtc*' | head -5)"
    [[ -z "$left" ]] || { echo "--uninstall left: $left"; bad=1; }
    return $bad
}

if [[ "${1:-}" != "--inside" ]]; then
    if staged; then echo "  ok   staged install, upgrade and uninstall of the WebRTC pieces"; else echo "  FAIL staged install/uninstall"; exit 1; fi
    command -v nft >/dev/null 2>&1 || { echo "  SKIP: nft not installed"; exit 77; }
    command -v unshare >/dev/null 2>&1 || { echo "  SKIP: unshare not installed"; exit 77; }
    unshare -rn true 2>/dev/null || { echo "  SKIP: unprivileged user+network namespaces are not available"; exit 77; }
    exec unshare -rn bash "$SELF" --inside
fi

NET="$SRC/webrtc/edy-rdp-webrtc-net.sh"
export EDY_RDP_WEBRTC_NFT="$SRC/hardening/edy-rdp-webrtc.nft" NFT="$(command -v nft)"
export EDY_RDP_WEBRTC_FWD_UID=0          # in this namespace the test process is uid 0: it plays the forwarder
fail=0
ok()  { printf '  ok   %s\n' "$*"; }
bad() { printf '  FAIL %s\n' "$*"; fail=1; }

ip link set lo up
ip link add other0 type dummy; ip link set other0 up
ip addr add 192.168.2.14/32 dev other0       # a listed forwarder address (the LAN address)
ip addr add 192.168.77.9/32 dev other0       # a local address that is NOT listed (a rogue / un-ignored interface)

# probe SRC DST_ADDR PORT -> "delivered" | "dropped": a receiver bound to DST_ADDR:PORT, one datagram from SRC.
probe() {
    python3 - "$1" "$2" "$3" <<'PY'
import socket, sys
src, dst, port = sys.argv[1], sys.argv[2], int(sys.argv[3])
r = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); r.bind((dst, port)); r.settimeout(0.4)
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind((src, 0))
try:
    s.sendto(b"x", (dst, port))      # an output-hook drop is reported to the sender as EPERM
except PermissionError:
    print("dropped"); sys.exit(0)
try:
    r.recvfrom(10); print("delivered")
except socket.timeout:
    print("dropped")
PY
}
expect() {   # expect WANT SRC DST PORT LABEL
    local got; got="$(probe "$2" "$3" "$4")"
    [[ "$got" == "$1" ]] && ok "$5 -> $got" || bad "$5: wanted $1, got $got"
}

# ---- fail closed before the interface exists, with an empty list -----------------------------------------------------------------
EDY_RDP_WEBRTC_LISTEN_ADDRS="" bash "$NET" start || bad "start with an empty list failed"
nft list table inet edy_rdp_webrtc >/dev/null 2>&1 && ok "table loaded with an empty list" || bad "table not loaded"
expect dropped 127.0.0.1 192.168.2.14 34901 "empty set: a listed-later address in the range is closed"
expect delivered 127.0.0.1 192.168.2.14 34964 "empty set: just outside the range is untouched"
expect delivered 127.0.0.1 192.168.2.14 34899 "empty set: just below the range is untouched"

# ---- the real start -----------------------------------------------------------------------------------------------------------------
export EDY_RDP_WEBRTC_LISTEN_ADDRS="192.168.2.14"
bash "$NET" start || bad "start failed"
bash "$NET" start || bad "second start is not idempotent"
bash "$NET" status >/dev/null && ok "status: table and interface present" || bad "status reports something missing"
ip -4 -br addr show dev edywrtc0 | grep -q "10.251.79.1/32" && ok "edywrtc0 carries 10.251.79.1/32" || bad "edywrtc0 address missing"
[[ "$(cat /proc/sys/net/ipv6/conf/edywrtc0/disable_ipv6)" == 1 ]] && ok "IPv6 is off on edywrtc0" || bad "IPv6 is on"
ip -4 -o addr show | grep -c "10.251.79.1" | grep -qx 1 && ok "the host-only address exists exactly once" || bad "address count"

expect delivered 10.251.79.1 10.251.79.1 34901 "forwarder -> Selkies (internal source, internal destination)"
expect dropped   127.0.0.1   10.251.79.1 34901 "another local source -> Selkies' address"
expect dropped   192.168.2.14 10.251.79.1 34901 "the LAN address as source -> Selkies' address"
expect delivered 127.0.0.1   192.168.2.14 34902 "client side -> a listed forwarder address in the range"
expect dropped   127.0.0.1   192.168.77.9 34903 "-> an UNLISTED local address in the range (a socket Selkies should not have)"
expect delivered 127.0.0.1   192.168.77.9 34964 "unlisted address, port above the range"
expect delivered 127.0.0.1   10.251.79.1 34964 "internal address, port above the range"
expect delivered 127.0.0.1 192.168.2.14 34900 "bottom of the range, listed address"

# SENDERS: only the forwarder's uid may send to the host-only address. Re-load the guard with a DIFFERENT forwarder uid: the same sender is now
# "another local user" and its datagram to the host-only address is dropped at the output hook (a user who bound 10.251.79.1 and wrote straight to Selkies).
EDY_RDP_WEBRTC_FWD_UID=12345 bash "$NET" reload || bad "reload with another uid failed"
expect dropped   10.251.79.1 10.251.79.1 34905 "a sender that is NOT the forwarder's uid -> Selkies' address"
expect delivered 127.0.0.1   192.168.2.14 34905 "the same sender -> a listed forwarder address (inbound path, not a send to Selkies)"
expect delivered 10.251.79.1 10.251.79.1 34964 "a non-forwarder sender, port outside the range"
EDY_RDP_WEBRTC_FWD_UID=0 bash "$NET" reload || bad "reload back failed"
expect delivered 10.251.79.1 10.251.79.1 34905 "the forwarder's own uid -> Selkies' address"

# a listen-address change is an atomic reload: the old address closes, the new one opens
EDY_RDP_WEBRTC_LISTEN_ADDRS="192.168.77.9" bash "$NET" reload || bad "reload failed"
expect dropped   127.0.0.1 192.168.2.14 34902 "after reload: the removed address is closed"
expect delivered 127.0.0.1 192.168.77.9 34903 "after reload: the new address is open"

# mutation check: the OLD behaviour (no fail-closed rule) lets the unlisted address through, so the test above CAN fail
nft delete rule inet edy_rdp_webrtc input handle "$(nft -a list chain inet edy_rdp_webrtc input | awk '/udp dport 34900-34963 drop # handle/ {print $NF}' | tail -1)" 2>/dev/null
expect delivered 127.0.0.1 192.168.2.14 34902 "MUTATION (final drop removed): the unlisted address is reachable, so the real test is able to fail"

# ---- stop removes everything ---------------------------------------------------------------------------------------------------------
bash "$NET" stop
nft list table inet edy_rdp_webrtc >/dev/null 2>&1 && bad "table survived stop" || ok "stop removed the table"
ip link show edywrtc0 >/dev/null 2>&1 && bad "interface survived stop" || ok "stop removed the interface"
bash "$NET" stop && ok "a second stop is harmless"
bash "$NET" status >/dev/null && bad "status is green after stop" || ok "status is red after stop"

((fail)) && { echo "RESULT: FAIL"; exit 1; }
echo "RESULT: PASS"
