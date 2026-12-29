# SPDX-License-Identifier: BSD-3-Clause
"""The broker's side of the opt-in WebRTC transport (docs/SELKIES.md, "WebRTC transport"): is it available to THIS caller, which address and
which client, which port, and the ICE credentials in the SDP the broker relays.

Everything that decides who may use the UDP path is here, and none of it comes from the page:
  * the CLIENT address is the RemoteHost of the caller's own Cockpit login session (logind), found from the pid the kernel reports for the
    broker connection (SO_PEERCRED), checked against the caller's uid and the configured client networks;
  * the LISTEN address is the one the kernel would use to answer that client, asked of the forwarder (the broker has no AF_INET), and it must
    be one of the configured addresses. The page only says which host name it was opened on; that hint can make the transport UNAVAILABLE
    (a front-door name is not an address of this host) but can never choose an address;
  * the PORT is taken from the broker's own table of sessions.
Nothing here logs an ICE password or a client address.
"""
import json
import os
import re
import socket
import struct
import subprocess

import edy_rdp_webrtc as W

REASONS = {
    "not-configured": "this host has no WebRTC transport set up (EDY_RDP_WEBRTC_LISTEN_ADDRS, deploy.sh --with-webrtc)",
    "forwarder-down": "the WebRTC forwarder is not running on this host",
    "not-direct": "this page was not opened on one of this host's own addresses (a front-door or other name): WebRTC is for direct LAN and VPN access",
    "no-cockpit-session": "the broker could not tie this request to a direct Cockpit login",
    "client-not-allowed": "the address this login came from is not an allowed client address",
    "route-mismatch": "the page's address is not the address this host answers that client from",
    "no-ports": "all the WebRTC ports are in use",
}

_SESSION_RE = re.compile(r"(?:^|/)session-(\d+)\.scope(?:/|$)")
_ICE_UFRAG_RE = re.compile(r"a=ice-ufrag:([A-Za-z0-9+/]+)")
_ICE_PWD_RE = re.compile(r"a=ice-pwd:([A-Za-z0-9+/]+)")
MAX_SIGNAL_TEXT = 256 * 1024         # a signalling message with an SDP is a few KB


def sdp_ice(text):
    """(ufrag, pwd) of the FIRST media/session description found in one signalling text frame from the server, or None. The frame is JSON
    (an SDP inside a string, newlines escaped) or, defensively, the SDP itself. Strict: only the base64 alphabet, only valid lengths."""
    if not isinstance(text, str) or len(text) > MAX_SIGNAL_TEXT or "ice-ufrag" not in text:
        return None
    strings = []
    try:
        doc = json.loads(text)
    except RecursionError:                      # a deeply nested document is not an SDP carrier
        return None
    except ValueError:
        strings.append(text)
    else:
        stack, n = [doc], 0
        while stack and n < 2000:
            o = stack.pop()
            n += 1
            if isinstance(o, str):
                strings.append(o)
            elif isinstance(o, dict):
                stack.extend(o.values())
            elif isinstance(o, list):
                stack.extend(o)
    for s in strings:
        u, p = _ICE_UFRAG_RE.search(s), _ICE_PWD_RE.search(s)
        if u and p and W.valid_ufrag(u.group(1)) and W.valid_pwd(p.group(1)):
            return u.group(1), p.group(1)
    return None


def read_env_file(path):
    """KEY=value lines of the .env (the shell grammar the installer validates: optional quotes, # comments), only the keys WebRTC reads. {} on any problem."""
    out = {}
    try:
        with open(path) as fh:
            for line in fh.read(1 << 20).splitlines():
                m = re.match(r"^(EDY_RDP_WEBRTC_[A-Z_]+)=(.*)$", line.strip())
                if m:
                    v = m.group(2).strip()
                    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                        v = v[1:-1]
                    out[m.group(1)] = v
    except OSError:
        return {}
    return out


class Planner:
    def __init__(self, addrs, nets, proxy_ips=(), run=subprocess.run, ctl=W.ctl_call, proc="/proc", loginctl="/usr/bin/loginctl", env_file=None):
        self.addrs, self.nets = list(addrs), list(nets)
        self.proxies = set(proxy_ips)
        self.run, self.ctl, self.proc, self.loginctl = run, ctl, proc, loginctl
        self.env_file, self._env_sig = env_file, None

    @classmethod
    def from_env(cls, env=os.environ):
        addrs = W.parse_addrs(env.get("EDY_RDP_WEBRTC_LISTEN_ADDRS", ""))
        nets = W.parse_nets(env.get("EDY_RDP_WEBRTC_CLIENT_NETS") or W.DEFAULT_CLIENT_NETS)
        proxies = W.parse_addrs(env.get("EDY_RDP_WEBRTC_PROXY_IPS", "")) or []
        pl = cls(addrs or [], nets or [], proxies, env_file=env.get("EDY_RDP_ENV_FILE") or None)
        if pl.env_file:
            pl._env_sig = pl._sig()
        return pl

    def _sig(self):
        try:
            st = os.stat(self.env_file)
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def refresh(self):
        """Re-read the addresses, networks and proxies from the .env when it changed (a running broker must not need a restart: that would cut every
        Selkies stream). Anything invalid switches the transport OFF (empty list), never on."""
        if not self.env_file:
            return
        sig = self._sig()
        if sig == self._env_sig:
            return
        self._env_sig = sig
        kv = read_env_file(self.env_file)
        addrs = W.parse_addrs(kv.get("EDY_RDP_WEBRTC_LISTEN_ADDRS", ""))
        nets = W.parse_nets(kv.get("EDY_RDP_WEBRTC_CLIENT_NETS") or W.DEFAULT_CLIENT_NETS)
        proxies = W.parse_addrs(kv.get("EDY_RDP_WEBRTC_PROXY_IPS", "")) or []
        self.addrs, self.nets, self.proxies = list(addrs or []), list(nets or []), set(proxies)

    # -- who holds the mux port on the host-only address ------------------------------------------------------------------------
    def internal_sockets(self, port):
        """uids of every UDP socket bound to INTERNAL_ADDR:port or to the wildcard on that port (/proc/net/udp, udp6). A squatter (a local user who
        bound the port before the desktop's Selkies did) shows up here; so does a stale socket that outlived a switch to WebSocket."""
        want = "%08X" % struct.unpack("<I", socket.inet_aton(W.INTERNAL_ADDR))[0]
        out = []
        for name, wild in (("udp", "0" * 8), ("udp6", "0" * 32)):
            try:
                with open("%s/net/%s" % (self.proc, name)) as fh:
                    lines = fh.read(4 << 20).splitlines()[1:]
            except OSError:
                continue
            for ln in lines:
                f = ln.split()
                if len(f) < 8 or ":" not in f[1]:
                    continue
                a, _, pt = f[1].rpartition(":")
                try:
                    if int(pt, 16) != port:
                        continue
                    if a == wild or (name == "udp" and a == want):
                        out.append(int(f[7]))
                except ValueError:
                    continue
        return out

    # -- the caller's Cockpit login --------------------------------------------------------------------------------------------
    def login_session(self, pid):
        """The logind session id of process `pid` (from its cgroup), or None."""
        try:
            with open("%s/%d/cgroup" % (self.proc, pid)) as fh:
                for line in fh.read(8192).splitlines():
                    m = _SESSION_RE.search(line.split(":", 2)[-1])
                    if m:
                        return int(m.group(1))
        except (OSError, ValueError):
            pass
        return None

    def client_of(self, uid, pid):
        """(client IPv4 string, None) or (None, reason): the RemoteHost of the caller's own direct Cockpit session."""
        sid = self.login_session(pid)
        if sid is None:
            return None, "no-cockpit-session"
        try:
            r = self.run([self.loginctl, "show-session", str(sid), "-p", "User", "-p", "Service", "-p", "Remote", "-p", "RemoteHost",
                          "-p", "State", "-p", "Class"], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return None, "no-cockpit-session"
        if r.returncode != 0:
            return None, "no-cockpit-session"
        kv = dict(l.split("=", 1) for l in (r.stdout or "").splitlines() if "=" in l)
        if kv.get("User") != str(uid) or kv.get("Service") != "cockpit" or kv.get("Remote") != "yes" or kv.get("Class") != "user" \
                or kv.get("State") not in ("active", "online"):
            return None, "no-cockpit-session"
        c = W.ipv4(kv.get("RemoteHost", ""))
        if c is None or not any(c in n for n in self.nets) or str(c) in self.proxies or str(c) in self.addrs:
            return None, "client-not-allowed"
        return str(c), None

    # -- the whole decision ----------------------------------------------------------------------------------------------------
    def plan(self, uid, pid, host):
        """{"ok": True, "listen": addr, "client": addr} or {"ok": False, "reason": code}. `host` is the page's location.hostname (a hint)."""
        self.refresh()
        if not self.addrs or not self.nets:
            return {"ok": False, "reason": "not-configured"}
        if not isinstance(host, str) or host not in self.addrs:
            return {"ok": False, "reason": "not-direct"}
        client, why = self.client_of(uid, pid)
        if client is None:
            return {"ok": False, "reason": why}
        try:
            r = self.ctl({"op": "route", "client": client})
        except (OSError, ValueError):
            return {"ok": False, "reason": "forwarder-down"}
        if not r.get("ok"):
            return {"ok": False, "reason": "route-mismatch" if r.get("error") == "not-listed" else "client-not-allowed"}
        if r.get("src") != host or r.get("src") not in self.addrs:
            return {"ok": False, "reason": "route-mismatch"}
        return {"ok": True, "listen": r["src"], "client": client}
