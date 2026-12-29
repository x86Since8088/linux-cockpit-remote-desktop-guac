#!/bin/bash
systemctl stop gwl-sel-1005 2>&1 | head -1; systemctl reset-failed gwl-sel-1005 2>/dev/null
EDY_RDP_SELKIES_SECRET_DIR=/run/gwl-test/secret /run/gwl-test/payload/selkies/edy-rdp-selkies-start cleanup 1005
sleep 8
runuser -u cptest -- python3 -I /run/gwl-test/rpc.py '{"op":"list"}' | cut -c1-120
