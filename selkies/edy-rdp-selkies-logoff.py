#!/usr/bin/python3
# SPDX-License-Identifier: BSD-3-Clause
#
# edy-rdp-selkies-logoff - "Log off remote desktop", run by the user INSIDE the Selkies desktop.
# Asks the root broker (/run/edy-rdp/selkies.sock, peer credentials) to end the caller's OWN Selkies
# desktop: `list` -> the entry whose run_uid (the account the desktop runs as) is ours -> `stop` by its public handle. It never calls
# systemctl itself (the broker owns linger and secret cleanup) and never touches the physical GNOME
# session. Framing is the broker's: 4-byte big-endian length (type byte + payload), type 0, JSON.
import json
import os
import socket
import struct
import sys

SOCK = os.environ.get("EDY_RDP_SELKIES_BROKER_SOCK", "/run/edy-rdp/selkies.sock")


def _recv(s, n):
    buf = b""
    while len(buf) < n:
        c = s.recv(n - len(buf))
        if not c:
            raise OSError("broker closed the connection")
        buf += c
    return buf


def call(path, obj):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(30)
    try:
        s.connect(path)
        body = json.dumps(obj).encode()
        s.sendall(struct.pack(">IB", len(body) + 1, 0) + body)
        n, = struct.unpack(">I", _recv(s, 4))
        if n < 1 or n > 65537:
            raise OSError("bad frame")
        _recv(s, 1)
        return json.loads(_recv(s, n - 1))
    finally:
        s.close()


def logoff(path=SOCK, uid=None):
    """Return 0 on success. Stops ONLY sessions whose uid is the caller's own."""
    uid = os.getuid() if uid is None else uid
    r = call(path, {"op": "list"})
    # The desktop THIS process lives in runs as `uid`: its row has run_uid == uid (the owner's login desktop,
    # or a companion's own desktop, where the row's uid is the real user). A user's companion desktop has a
    # different run_uid, so Log off inside the login desktop never ends it (and the reverse).
    mine = [x for x in (r.get("sessions") or []) if isinstance(x, dict) and x.get("run_uid", x.get("uid")) == uid
            and isinstance(x.get("public"), str)]
    if not r.get("ok") or not mine:
        print("edy-rdp-selkies-logoff: no Selkies desktop of yours is registered", file=sys.stderr)
        return 1
    rc = 0
    for x in mine:
        if not call(path, {"op": "stop", "public": x["public"]}).get("ok"):
            rc = 1
    return rc


if __name__ == "__main__":
    try:
        sys.exit(logoff())
    except (OSError, ValueError, struct.error) as e:
        print("edy-rdp-selkies-logoff: %s" % e, file=sys.stderr)
        sys.exit(2)
