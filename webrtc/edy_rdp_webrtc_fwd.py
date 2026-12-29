#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
"""edy-rdp-webrtc-fwd: the UDP forwarder of the opt-in WebRTC transport (docs/SELKIES.md, "WebRTC transport").

WHY IT EXISTS. A WebRTC desktop's media goes browser <-> Selkies over UDP. Selkies is a USER unit: it cannot be put in a network
namespace, and it binds every address it is not told to ignore. So Selkies is given ONE host-only address (edywrtc0, 10.251.79.1) and
this small unprivileged service listens on the address the browser actually used (192.168.2.14, the WireGuard or tailnet address...)
and forwards, flow by flow, to it. The Selkies mux port and the public port are the same number (Selkies advertises one).

WHAT MAY OPEN A FLOW. Only a datagram that is a well-formed STUN Binding request whose USERNAME names an ICE ufrag the broker has
registered for THIS port, whose MESSAGE-INTEGRITY verifies with that session's ICE password, and whose source IP is the one client
address the broker registered. Anything else is dropped without a reply (nothing here can be used to reflect or amplify, and a probe
learns nothing). After that the source address:port is mapped to its own upstream socket; datagrams from a mapped source are relayed
untouched. A source that moves (another port, same client IP) must pass the same check again to get a flow of its own.

WHO MAY REGISTER. Only the root Selkies broker, over the control socket (SO_PEERCRED uid 0). The ufrag and password come from the SDP the
broker itself relays between the session's own Selkies and the browser; the port is the one the broker gave that session; the target
address is this program's own constant. A user has no way to name a port, an address or a target.

SECRETS. ICE passwords live in this process's memory only. They are never logged, never written, never in a counter or in `status`.
"""
import argparse
import asyncio
import errno
import json
import logging
import os
import signal
import socket
import struct
import sys
import time
from collections import OrderedDict

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import edy_rdp_webrtc as W   # noqa: E402

log = logging.getLogger("edy-rdp-webrtc-fwd")

MAX_SESSIONS = 16               # ports in use at once (the range has 64; this is the cap this host honours)
MAX_FLOWS_PER_SESSION = 6       # one per ICE pair a browser may use, plus a re-bind
MAX_FLOWS_TOTAL = 96
MAX_CREDS_PER_SESSION = 16      # one per (re)connect of the page; the oldest is forgotten
MAX_DATAGRAM = 2048             # a WebRTC datagram is under the path MTU
IDLE_SECONDS = 60.0             # a flow with no packet either way for this long is closed (ICE consent checks come every ~5 s)
MAX_TTL = 24 * 3600.0           # a registration the broker forgot to release dies after this
# Work done for a source that has no flow yet (parse + one HMAC per datagram). Spent ONLY by datagrams from the registered client IP (every other
# source is dropped before it costs anything), per source address:port, so one noisy port cannot starve the client's real one; a second, large
# per-port cap bounds the total. What remains (docs/SELKIES.md): a host on the same network segment that knows a ufrag (it is in the clear in every
# ICE check) and spoofs the client's IP with many different source ports can use up the per-port cap and make NEW checks wait; flows that are already
# mapped carry on, the browser repeats its checks, and the flood is visible in `status` (drop_ratelimit).
FLOW_RATE = 4000.0              # a known flow's flood guard (media, data channel and RTCP of one browser stay far below it)
FLOW_BURST = 8000.0
SRC_RATE = 20.0
SRC_BURST = 40.0
SRC_TABLE = 256                 # source buckets kept (oldest forgotten)
UNVERIFIED_RATE = 1000.0        # per-port ceiling over all sources
UNVERIFIED_BURST = 2000.0
FLOW_EVICT_IDLE = 2.0           # a full table evicts its oldest flow if that one has been quiet this long (reconnect churn), else refuses the newcomer
TXID_MEMORY = 512               # recent accepted STUN transaction ids kept (a replay of one from another source is refused)
CTL_LINE_MAX = 4096
COUNTERS = ("rx", "drop_no_registration", "drop_not_webrtc", "drop_bad_length", "drop_stun_class", "rx_unmapped", "drop_ratelimit", "drop_wrong_client", "drop_flow_cap", "drop_replay", "drop_oversize", "drop_opening", "evicted_flows", "accepted", "c2s", "s2c", "expired_flows")


class Session:
    """One WebRTC desktop: a listening socket on (listen, port), its registered ICE credentials, and its flows."""

    def __init__(self, port, listen, client, now, ttl):
        self.port, self.listen, self.client = port, listen, client
        self.creds = OrderedDict()                  # ufrag -> password bytes
        self.flows = {}                             # (ip, port) -> Flow
        self.expires = now + ttl
        self.tokens, self.tokens_at = UNVERIFIED_BURST, now
        self.src = OrderedDict()                    # (ip, port) -> [tokens, at]
        self.fbuckets = OrderedDict()               # known flows: (ip, port) -> [tokens, at]
        self.cpwds = OrderedDict()                  # the client's own ice-pwd values (from its SDP answer): they key its Binding SUCCESS responses
        self.stun_other = {}                        # STUN message types (not requests) that arrived on known flows, as "0x0101" -> n
        self.txids = OrderedDict()                  # txid -> source it was accepted from
        self.transport = None
        self.count = {k: 0 for k in COUNTERS}
        self.drops = {}                             # StunError reason -> n

    def client_key(self):
        return (self.client, 0)

    def lookup(self, ufrag):
        return self.creds.get(ufrag)


class Flow(asyncio.DatagramProtocol):
    """One mapped client source and its own upstream socket to Selkies' mux port."""

    def __init__(self, fwd, sess, src, now):
        self.fwd, self.sess, self.src, self.last = fwd, sess, src, now
        self.tr = None

    def connection_made(self, tr):
        self.tr = tr

    def datagram_received(self, data, addr):
        self.last = self.fwd.now()
        if self.sess.transport is not None and len(data) <= MAX_DATAGRAM:
            self.sess.count["s2c"] += 1
            self.sess.transport.sendto(data, self.src)

    def error_received(self, exc):                  # ICMP unreachable from a not-yet-listening Selkies: nothing to do, the client retries
        pass


class Listener(asyncio.DatagramProtocol):
    def __init__(self, fwd, sess):
        self.fwd, self.sess = fwd, sess

    def connection_made(self, tr):
        self.sess.transport = tr

    def datagram_received(self, data, addr):
        self.fwd.on_datagram(self.sess, data, addr)

    def error_received(self, exc):
        pass


class Forwarder:
    def __init__(self, listen_addrs, client_nets, internal=W.INTERNAL_ADDR, port_min=W.PORT_MIN, port_max=W.PORT_MAX,
                 now=time.monotonic, max_sessions=MAX_SESSIONS):
        self.listen_addrs, self.client_nets = list(listen_addrs), list(client_nets)
        self.internal, self.port_min, self.port_max = internal, port_min, port_max
        self.now = now
        self.max_sessions = max_sessions
        self.sessions = {}                          # port -> Session
        self.total_flows = 0
        self.global_count = {"ctl_denied": 0, "ctl_bad": 0}

    # ---- the data path -----------------------------------------------------------------------------------------------------
    # ---- the order of the checks (owner requirement): cheapest first, every drop counted by its reason, and NEVER a reply -----------------------------
    #   1  the port has a live registration                              drop_no_registration
    #   2  the source IP is the registered client                        drop_wrong_client     (costs nothing; every rate limit below comes AFTER this and is per source)
    #   3  a KNOWN flow (source IP and port): the first byte is a WebRTC class (RFC 7983: STUN 0-3, DTLS 20-63, RTP/RTCP 128-191) with a sane length
    #                                                                    drop_not_webrtc, drop_bad_length, drop_oversize
    #   4  STUN on a known flow: well-formed, this session's ufrag, valid MESSAGE-INTEGRITY (a Binding request); other STUN classes see STUN_OTHER below
    #                                                                    drops{<stun reason>}, drop_stun_class
    #   5  an UNKNOWN flow: only a valid signed Binding request opens one  drops{<stun reason>}, drop_replay, drop_flow_cap
    # Only what passes is forwarded to Selkies.
    @staticmethod
    def classify(data):
        """None if `data` looks like WebRTC traffic (RFC 7983 first-byte ranges and the minimum length of each class), else the drop reason."""
        n = len(data)
        if n == 0:
            return "drop_bad_length"
        b = data[0]
        if b <= 3:
            return None if n >= 20 else "drop_bad_length"            # STUN
        if 20 <= b <= 63:
            return None if n >= 13 else "drop_bad_length"            # DTLS
        if 128 <= b <= 191:
            return None if n >= 12 else "drop_bad_length"            # RTP / RTCP
        return "drop_not_webrtc"                                      # ZRTP 16-19, TURN channel data 64-79, QUIC, anything else

    @staticmethod
    def _take(buckets, key, rate, burst, now, table=SRC_TABLE):
        """One token from the per-source bucket `key` (created full), True if there was one."""
        b = buckets.get(key)
        if b is None:
            b = buckets[key] = [burst, now]
            while len(buckets) > table:
                buckets.popitem(last=False)
        else:
            buckets.move_to_end(key)
        b[0] = min(burst, b[0] + (now - b[1]) * rate); b[1] = now
        if b[0] < 1.0:
            return False
        b[0] -= 1.0
        return True

    def _known_stun(self, sess, data, now):
        """Step 4. Returns True to forward. What arrives on a known flow (measured, docs/SELKIES.md): Binding requests (ICE and consent checks, with USERNAME and
        MESSAGE-INTEGRITY keyed with the server's password: verified like the first one); under ICE-lite Selkies sends no checks of its own, so there are no
        responses to them, and anything else of the STUN class (responses, indications, errors) is not part of the conversation and is dropped and counted."""
        mtype = (data[0] << 8) | data[1] if len(data) >= 2 else -1
        if mtype == W.BINDING_SUCCESS and sess.cpwds:
            # the browser's answer to a check Selkies sent (measured: they arrive on every live session and the connection dies if they are dropped)
            if not self._take(sess.src, ("stun",) + sess.client_key(), SRC_RATE, SRC_BURST, now):
                sess.count["drop_ratelimit"] += 1
                return False
            try:
                W.check_binding_response(data, [p.encode() for p in sess.cpwds])
            except W.StunError as exc:
                k = "response-" + exc.reason
                sess.drops[k] = sess.drops.get(k, 0) + 1
                return False
            return True
        if mtype != W.BINDING_REQUEST:
            sess.count["drop_stun_class"] += 1
            k = "0x%04x" % mtype if mtype >= 0 else "short"
            sess.stun_other[k] = sess.stun_other.get(k, 0) + 1
            return False
        if not self._take(sess.src, ("stun",) + sess.client_key(), SRC_RATE, SRC_BURST, now):
            sess.count["drop_ratelimit"] += 1
            return False
        try:
            W.check_binding_request(data, sess.lookup)
        except W.StunError as exc:
            sess.drops[exc.reason] = sess.drops.get(exc.reason, 0) + 1
            return False
        return True

    def on_datagram(self, sess, data, addr):
        now = self.now()
        sess.count["rx"] += 1
        if not sess.creds or now >= sess.expires:   # 1: nothing registered (or it lapsed): nobody is expected here
            sess.count["drop_no_registration"] += 1
            return
        if addr[0] != sess.client:                  # 2: only the one client the broker registered; costs nothing and spends no budget
            sess.count["drop_wrong_client"] += 1
            return
        flow = sess.flows.get(addr)
        if flow is not None:
            # 3: a known flow
            if not self._take(sess.fbuckets, addr, FLOW_RATE, FLOW_BURST, now):     # per-source flood guard, after step 2
                sess.count["drop_ratelimit"] += 1
                return
            if len(data) > MAX_DATAGRAM:
                sess.count["drop_oversize"] += 1
                return
            why = self.classify(data)
            if why is not None:
                sess.count[why] += 1
                return
            if data[0] <= 3 and not self._known_stun(sess, data, now):                 # 4
                return
            flow.last = now
            if flow.tr is None:                     # its upstream socket is still being made: ICE retransmits, drop this one
                sess.count["drop_opening"] += 1
                return
            sess.count["c2s"] += 1
            flow.tr.sendto(data)
            return
        # 5: an unknown flow
        sess.count["rx_unmapped"] += 1
        if len(data) > W.MAX_STUN:
            sess.count["drop_oversize"] += 1
            return
        b = sess.src.get(addr)
        if b is None:
            b = sess.src[addr] = [SRC_BURST, now]
            while len(sess.src) > SRC_TABLE:
                sess.src.popitem(last=False)
        else:
            sess.src.move_to_end(addr)
        b[0] = min(SRC_BURST, b[0] + (now - b[1]) * SRC_RATE); b[1] = now
        sess.tokens = min(UNVERIFIED_BURST, sess.tokens + (now - sess.tokens_at) * UNVERIFIED_RATE)
        sess.tokens_at = now
        if b[0] < 1.0 or sess.tokens < 1.0:         # bounded work: dropped unread
            sess.count["drop_ratelimit"] += 1
            return
        b[0] -= 1.0
        sess.tokens -= 1.0
        try:
            _ufrag, txid = W.check_binding_request(data, sess.lookup)
        except W.StunError as exc:
            sess.drops[exc.reason] = sess.drops.get(exc.reason, 0) + 1
            return
        seen = sess.txids.get(txid)
        if seen is not None and seen != addr:       # the same check replayed from another source port
            sess.count["drop_replay"] += 1
            return
        if len(sess.flows) >= MAX_FLOWS_PER_SESSION or self.total_flows >= MAX_FLOWS_TOTAL:
            # a reconnecting page leaves its old flows behind until they idle out: make room by evicting the oldest QUIET one of this session
            old = min(sess.flows.values(), key=lambda f: f.last, default=None)
            if old is not None and len(sess.flows) >= MAX_FLOWS_PER_SESSION and now - old.last >= FLOW_EVICT_IDLE:
                sess.count["evicted_flows"] += 1
                self._drop_flow(sess, old)
            if len(sess.flows) >= MAX_FLOWS_PER_SESSION or self.total_flows >= MAX_FLOWS_TOTAL:
                sess.count["drop_flow_cap"] += 1
                return
        sess.txids[txid] = addr
        while len(sess.txids) > TXID_MEMORY:
            sess.txids.popitem(last=False)
        flow = Flow(self, sess, addr, now)
        sess.flows[addr] = flow                     # reserve before the socket exists: a second copy of the packet finds the entry
        self.total_flows += 1
        asyncio.ensure_future(self._open_flow(sess, flow, data))

    async def _open_flow(self, sess, flow, first):
        try:
            await asyncio.get_running_loop().create_datagram_endpoint(
                lambda: flow, remote_addr=(self.internal, sess.port), local_addr=(self.internal, 0))
        except OSError as exc:
            log.warning("port %d: no upstream socket (%s)", sess.port, exc.__class__.__name__)
            self._drop_flow(sess, flow)
            return
        if sess.flows.get(flow.src) is not flow:    # released while connecting
            flow.tr.close()
            return
        sess.count["accepted"] += 1
        sess.count["c2s"] += 1
        flow.tr.sendto(first)

    def _drop_flow(self, sess, flow):
        if sess.flows.get(flow.src) is flow:
            del sess.flows[flow.src]
            self.total_flows -= 1
        if flow.tr is not None:
            flow.tr.close()

    # ---- registrations (control socket) ------------------------------------------------------------------------------------
    async def register(self, req):
        port, listen, client = req.get("port"), req.get("listen"), req.get("client")
        ufrag, pwd = req.get("ufrag"), req.get("pwd")
        ttl = req.get("ttl", 3600)
        if not (isinstance(port, int) and not isinstance(port, bool) and self.port_min <= port <= self.port_max):
            return {"ok": False, "error": "bad-port"}
        if listen not in self.listen_addrs:         # the forwarder's OWN allow-list, whatever the broker asks
            return {"ok": False, "error": "bad-listen"}
        c = W.ipv4(client)
        if c is None or not any(c in n for n in self.client_nets) or str(c) in self.listen_addrs or str(c) == self.internal:
            return {"ok": False, "error": "bad-client"}
        if not W.valid_ufrag(ufrag) or not W.valid_pwd(pwd):
            return {"ok": False, "error": "bad-credentials"}
        if not isinstance(ttl, (int, float)) or isinstance(ttl, bool) or ttl <= 0:
            return {"ok": False, "error": "bad-ttl"}
        ttl = min(float(ttl), MAX_TTL)
        now = self.now()
        sess = self.sessions.get(port)
        if sess is None:
            if len(self.sessions) >= self.max_sessions:
                return {"ok": False, "error": "too-many-sessions"}
            sess = Session(port, listen, str(c), now, ttl)
            try:
                for attempt in (0, 1):               # a port just released is closed on the loop's next turn: one short retry
                    try:
                        await asyncio.get_running_loop().create_datagram_endpoint(
                            lambda: Listener(self, sess), local_addr=(listen, port))
                        break
                    except OSError as exc:
                        if attempt or exc.errno != errno.EADDRINUSE:
                            raise
                        await asyncio.sleep(0.1)
            except OSError as exc:
                log.warning("port %d: cannot listen on %s (%s)", port, listen, exc.__class__.__name__)
                return {"ok": False, "error": "bind"}
            if port in self.sessions:               # a concurrent register got there first
                sess.transport.close()
                return {"ok": False, "error": "conflict"}
            self.sessions[port] = sess
            log.info("port %d: listening on %s for one client", port, listen)
        elif sess.listen != listen or sess.client != str(c):
            return {"ok": False, "error": "conflict"}   # a port belongs to ONE address and ONE client for its whole life
        sess.creds.pop(ufrag, None)
        sess.creds[ufrag] = pwd.encode()
        while len(sess.creds) > MAX_CREDS_PER_SESSION:
            sess.creds.popitem(last=False)
        sess.expires = max(sess.expires, now + ttl)
        return {"ok": True}

    def client_pwd(self, port, pwd):
        """Record the client's own ICE password for a port (it keys the client's STUN responses). Unknown port: not ok."""
        sess = self.sessions.get(port) if isinstance(port, int) and not isinstance(port, bool) else None
        if sess is None:
            return {"ok": False, "error": "unknown-port"}
        if not W.valid_pwd(pwd):
            return {"ok": False, "error": "bad-credentials"}
        sess.cpwds.pop(pwd, None)
        sess.cpwds[pwd] = True
        while len(sess.cpwds) > MAX_CREDS_PER_SESSION:
            sess.cpwds.popitem(last=False)
        return {"ok": True}

    def renew(self, port, ttl):
        """Extend a live registration without re-sending any credential (the broker does this while its session lives). Unknown port: not ok, and the
        broker then registers again (the forwarder restarted, or the registration expired)."""
        sess = self.sessions.get(port) if isinstance(port, int) and not isinstance(port, bool) else None
        if sess is None:
            return {"ok": False, "error": "unknown-port"}
        if not isinstance(ttl, (int, float)) or isinstance(ttl, bool) or ttl <= 0:
            return {"ok": False, "error": "bad-ttl"}
        sess.expires = max(sess.expires, self.now() + min(float(ttl), MAX_TTL))
        return {"ok": True, "creds": len(sess.creds)}

    def release(self, port):
        sess = self.sessions.pop(port, None) if isinstance(port, int) and not isinstance(port, bool) else None
        if sess is None:
            return {"ok": True, "released": False}
        for flow in list(sess.flows.values()):
            self._drop_flow(sess, flow)
        if sess.transport is not None:
            sess.transport.close()
        sess.creds.clear()
        log.info("port %d: released", port)
        return {"ok": True, "released": True}

    def route(self, client):
        """Which of OUR addresses the kernel would use to reach `client` (a UDP connect() sends nothing). This is how the broker learns the
        listen address server-side: the address the return path leaves from, never a value the page names. None unless it is a configured one."""
        c = W.ipv4(client)
        if c is None or not any(c in n for n in self.client_nets):
            return {"ok": False, "error": "bad-client"}
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((str(c), 9))
            src = s.getsockname()[0]
        except OSError:
            return {"ok": False, "error": "no-route"}
        finally:
            s.close()
        if src not in self.listen_addrs:
            return {"ok": False, "error": "not-listed", "src": src}
        return {"ok": True, "src": src}

    def status(self):
        """Counters and shape only: no ufrag, no password, no client address."""
        return {"ok": True, "sessions": {str(p): {"flows": len(s.flows), "creds": len(s.creds), "count": dict(s.count), "drops": dict(s.drops), "stun_other": dict(s.stun_other)}
                                         for p, s in self.sessions.items()},
                "total_flows": self.total_flows, "max_sessions": self.max_sessions, "ctl": dict(self.global_count)}

    def reap(self):
        now = self.now()
        for p, s in list(self.sessions.items()):
            if now >= s.expires:
                log.info("port %d: registration expired", p)
                self.release(p)
                continue
            for f in list(s.flows.values()):
                if now - f.last > IDLE_SECONDS:
                    s.count["expired_flows"] += 1
                    self._drop_flow(s, f)

    def handle_ctl(self, line):
        """Synchronous part of one control request (register is a coroutine, see ctl_dispatch)."""
        try:
            req = json.loads(line)
        except ValueError:
            req = None
        if not isinstance(req, dict) or not isinstance(req.get("op"), str):
            self.global_count["ctl_bad"] += 1
            return None
        return req

    async def ctl_dispatch(self, req):
        op = req["op"]
        if op == "register":
            return await self.register(req)
        if op == "cpwd":
            return self.client_pwd(req.get("port"), req.get("pwd"))
        if op == "renew":
            return self.renew(req.get("port"), req.get("ttl", 3600))
        if op == "release":
            return self.release(req.get("port"))
        if op == "route":
            return self.route(req.get("client"))
        if op == "status":
            return self.status()
        self.global_count["ctl_bad"] += 1
        return {"ok": False, "error": "bad-op"}


async def ctl_client(fwd, reader, writer):
    """One control connection: SO_PEERCRED uid must be 0 (the broker). One JSON object per line, size bounded, strict keys."""
    try:
        sock = writer.get_extra_info("socket")
        pid, uid, _gid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
        if uid != 0:
            fwd.global_count["ctl_denied"] += 1
            return
        for _ in range(64):
            try:
                line = await asyncio.wait_for(reader.readuntil(b"\n"), timeout=10.0)
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError):
                return
            if len(line) > CTL_LINE_MAX:
                return
            req = fwd.handle_ctl(line)
            out = {"ok": False, "error": "bad-request"} if req is None else await fwd.ctl_dispatch(req)
            writer.write(json.dumps(out, separators=(",", ":")).encode() + b"\n")
            await writer.drain()
    except (OSError, ValueError):
        pass
    finally:
        try:
            writer.close()
        except OSError:
            pass


async def run(fwd, ctl_path):
    try:
        os.unlink(ctl_path)
    except FileNotFoundError:
        pass
    old = os.umask(0o077)
    try:
        server = await asyncio.start_unix_server(lambda r, w: ctl_client(fwd, r, w), path=ctl_path, limit=CTL_LINE_MAX * 2)
    finally:
        os.umask(old)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for s in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(s, stop.set)
    log.info("control socket %s; listen addresses %s; internal target %s; ports %d-%d", ctl_path, ",".join(fwd.listen_addrs) or "(none)",
             fwd.internal, fwd.port_min, fwd.port_max)
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            fwd.reap()
    for p in list(fwd.sessions):
        fwd.release(p)
    server.close()


def config_from_env(env=os.environ):
    addrs = W.parse_addrs(env.get("EDY_RDP_WEBRTC_LISTEN_ADDRS", ""))
    nets = W.parse_nets(env.get("EDY_RDP_WEBRTC_CLIENT_NETS") or W.DEFAULT_CLIENT_NETS)
    if addrs is None:
        raise SystemExit("EDY_RDP_WEBRTC_LISTEN_ADDRS: a comma-separated list of this host's own IPv4 addresses (not loopback, link-local or %s)" % W.INTERNAL_ADDR)
    if not nets:
        raise SystemExit("EDY_RDP_WEBRTC_CLIENT_NETS: a comma-separated list of private or 100.64.0.0/10 IPv4 networks")
    return addrs, nets


def main(argv=None):
    ap = argparse.ArgumentParser(description="edy-rdp WebRTC UDP forwarder")
    ap.add_argument("--log-level", default=os.environ.get("EDY_RDP_LOG_LEVEL", "info"))
    ap.add_argument("--runtime-dir", default=os.environ.get("RUNTIME_DIRECTORY", W.RUNTIME_DIR))
    a = ap.parse_args(argv)
    logging.basicConfig(level=getattr(logging, str(a.log_level).upper(), logging.INFO), format="%(name)s: %(levelname)s %(message)s")
    addrs, nets = config_from_env()
    fwd = Forwarder(addrs, nets)
    asyncio.run(run(fwd, os.path.join(a.runtime_dir.split(":")[0], W.CTL_NAME)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
