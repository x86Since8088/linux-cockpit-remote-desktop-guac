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


class Planner:
    def __init__(self, addrs, nets, proxy_ips=(), run=subprocess.run, ctl=W.ctl_call, proc="/proc", loginctl="/usr/bin/loginctl"):
        self.addrs, self.nets = list(addrs), list(nets)
        self.proxies = set(proxy_ips)
        self.run, self.ctl, self.proc, self.loginctl = run, ctl, proc, loginctl

    @classmethod
    def from_env(cls, env=os.environ):
        addrs = W.parse_addrs(env.get("EDY_RDP_WEBRTC_LISTEN_ADDRS", ""))
        nets = W.parse_nets(env.get("EDY_RDP_WEBRTC_CLIENT_NETS") or W.DEFAULT_CLIENT_NETS)
        proxies = W.parse_addrs(env.get("EDY_RDP_WEBRTC_PROXY_IPS", "")) or []
        return cls(addrs or [], nets or [], proxies)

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
