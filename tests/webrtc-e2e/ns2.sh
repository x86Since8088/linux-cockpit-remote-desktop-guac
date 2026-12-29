#!/bin/bash
# root job: host netns gwl-ns (192.168.71.14) + client netns gwl-cl (192.168.71.1, no other route), the real net script inside gwl-ns
set -euo pipefail
SRC=/tmp/claude-1000/guac-webrtc-local
ip netns add gwl-ns; ip netns add gwl-cl
ip link add gwl-c type veth peer name gwl-n2
ip link set gwl-c netns gwl-cl; ip link set gwl-n2 netns gwl-ns
ip -n gwl-cl addr add 192.168.71.1/24 dev gwl-c; ip -n gwl-cl link set gwl-c up; ip -n gwl-cl link set lo up
ip -n gwl-ns addr add 192.168.71.14/24 dev gwl-n2; ip -n gwl-ns link set gwl-n2 up; ip -n gwl-ns link set lo up
install -d -m 0755 /run/gwl-test
EDY_RDP_WEBRTC_FWD_UID=1005 EDY_RDP_WEBRTC_LISTEN_ADDRS=192.168.71.14 EDY_RDP_WEBRTC_NFT=$SRC/hardening/edy-rdp-webrtc.nft ip netns exec gwl-ns bash $SRC/webrtc/edy-rdp-webrtc-net.sh start
ip -n gwl-ns -br a; ip netns exec gwl-ns nft list table inet edy_rdp_webrtc | grep -c "skuid != 1005"
