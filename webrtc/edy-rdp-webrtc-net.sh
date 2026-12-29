#!/bin/bash
# SPDX-License-Identifier: BSD-3-Clause
#
# edy-rdp-webrtc-net start|stop|reload|status - the root half of the opt-in WebRTC transport (docs/SELKIES.md, "WebRTC transport").
#
#   start   create the dummy interface edywrtc0 with the host-only address 10.251.79.1/32 (IPv6 off on it), and load the nft table
#           edy_rdp_webrtc with its `fwd_addrs` set filled from EDY_RDP_WEBRTC_LISTEN_ADDRS, in ONE nft transaction. The table is
#           loaded FIRST: the range is closed before anything can listen in it.
#   reload  reload the table only (a changed listen-address list), with no window (atomic replace).
#   stop    delete the table and the interface.
#   status  print one line per fact; exit 0 only when both exist.
#
# Nothing here reads a secret. The address list comes from the .env (the unit's EnvironmentFile) and is validated: IPv4 literals only.
set -uo pipefail
IFACE=${EDY_RDP_WEBRTC_IFACE:-edywrtc0}
ADDR=${EDY_RDP_WEBRTC_INTERNAL_ADDR:-10.251.79.1}
RULES=${EDY_RDP_WEBRTC_NFT:-/etc/nftables.d/edy-rdp-webrtc.nft}
NFT=${NFT:-/usr/sbin/nft}
IP=${IP:-ip}
TABLE="inet edy_rdp_webrtc"; SET=fwd_addrs

addrs() {   # validated listen addresses, one per line; fails (and prints nothing) on a bad entry
    local a out=()
    IFS=',' read -r -a list <<<"${EDY_RDP_WEBRTC_LISTEN_ADDRS// /}"
    for a in "${list[@]}"; do
        [[ -n "$a" ]] || continue
        [[ "$a" =~ ^([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})$ ]] || { echo "bad listen address '$a'" >&2; return 1; }
        local i; for i in 1 2 3 4; do (( BASH_REMATCH[i] <= 255 )) || { echo "bad listen address '$a'" >&2; return 1; }; done
        [[ "$a" != "$ADDR" && "$a" != 127.* && "$a" != 0.* && "$a" != 169.254.* ]] || { echo "refused listen address '$a'" >&2; return 1; }
        out+=("$a")
    done
    ((${#out[@]})) && printf '%s\n' "${out[@]}"
    return 0
}

FWD_USER=${EDY_RDP_WEBRTC_USER:-edy-rdp-webrtc}
fwd_uid() {   # the forwarder's static uid (EDY_RDP_WEBRTC_FWD_UID overrides it for the kernel test); no such account = no table (fail closed)
    local u="${EDY_RDP_WEBRTC_FWD_UID:-$(id -u -- "$FWD_USER" 2>/dev/null)}"
    [[ "$u" =~ ^[0-9]+$ ]] || { echo "no account $FWD_USER: the forwarder's sender rule cannot be written (deploy.sh --with-webrtc creates it)" >&2; return 1; }
    printf '%s\n' "$u"
}

load_table() {
    local list uid
    list="$(addrs)" || return 1
    uid="$(fwd_uid)" || return 1
    { sed "s/@FWD_UID@/$uid/g" -- "$RULES"
      [[ -z "$list" ]] || echo "add element $TABLE $SET { $(paste -sd, <<<"$list") }"
    } | "$NFT" -f -
}

case "${1:-}" in
  start)
    [[ -r "$RULES" ]] || { echo "missing $RULES" >&2; exit 1; }
    load_table || exit 1
    if ! "$IP" link show "$IFACE" >/dev/null 2>&1; then
        "$IP" link add "$IFACE" type dummy || exit 1
    fi
    # no IPv6 (no link-local address for Selkies to bind), then the one address, then up
    [[ -w "/proc/sys/net/ipv6/conf/$IFACE/disable_ipv6" ]] && echo 1 > "/proc/sys/net/ipv6/conf/$IFACE/disable_ipv6"
    "$IP" -4 addr replace "$ADDR/32" dev "$IFACE" || exit 1
    "$IP" link set "$IFACE" up || exit 1
    ;;
  reload)
    load_table || exit 1 ;;
  stop)
    "$NFT" delete table $TABLE 2>/dev/null || true
    "$IP" link del "$IFACE" 2>/dev/null || true
    ;;
  status)
    rc=0
    if "$NFT" list table $TABLE >/dev/null 2>&1; then echo "nft: table $TABLE loaded"; else echo "nft: table $TABLE NOT loaded"; rc=1; fi
    if "$IP" -4 addr show dev "$IFACE" 2>/dev/null | grep -q "inet $ADDR/32"; then echo "iface: $IFACE has $ADDR"; else echo "iface: $IFACE or $ADDR missing"; rc=1; fi
    exit $rc ;;
  *) echo "usage: $0 start|stop|reload|status" >&2; exit 2 ;;
esac
