#!/usr/bin/env python3
"""tests/webrtc_test.py - the WebRTC transport's infrastructure (1.26.0): the STUN parser, the forwarder, the control protocol, and
that the nft file, the units, the sysctl reservation, the installer lists and the .env agree on the same numbers.

Non-root, loopback only (127.0.0.0/8 addresses stand in for the LAN address, the client and the host-only address). Nothing on the host
is changed. Run by run_tests.sh.
"""
import asyncio
import hashlib
import hmac
import json
import os
import random
import re
import socket
import struct
import subprocess
import sys
import tempfile
import unittest
import binascii
import ipaddress

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(SRC, "webrtc"))
import edy_rdp_webrtc as W            # noqa: E402
import edy_rdp_webrtc_fwd as F        # noqa: E402

UF = "AbCdEfGh"                        # a server ufrag
PW = "0123456789abcdefghijklmnopqrst"  # an ICE password (30 chars)
CLIENT_UF = "zzzz"


def build(user=UF + ":" + CLIENT_UF, pw=PW, mtype=1, mi=True, fingerprint=False, tx=None, extra_before=b"", extra_after=b"", good_mi=True, good_fp=True):
    """A STUN message as a browser writes an ICE check (and, with the flags, as an attacker mangles one)."""
    tx = tx or os.urandom(12)
    u = user.encode()
    attrs = extra_before + struct.pack(">HH", W.ATTR_USERNAME, len(u)) + u + b"\0" * (-len(u) % 4)
    body = attrs
    if mi:
        hdr = struct.pack(">HHI", mtype, len(attrs) + 24, W.MAGIC) + tx
        mac = hmac.new(pw.encode(), hdr + attrs, hashlib.sha1).digest()
        if not good_mi:
            mac = bytes(b ^ 0xFF for b in mac)
        body = attrs + struct.pack(">HH", W.ATTR_MESSAGE_INTEGRITY, 20) + mac
    body += extra_after
    if fingerprint:
        hdr = struct.pack(">HHI", mtype, len(body) + 8, W.MAGIC) + tx
        crc = (binascii.crc32(hdr + body) & 0xFFFFFFFF) ^ W.FINGERPRINT_XOR
        if not good_fp:
            crc ^= 1
        body += struct.pack(">HHI", W.ATTR_FINGERPRINT, 4, crc)
    return struct.pack(">HHI", mtype, len(body), W.MAGIC) + tx + body


def lookup(u):
    return PW.encode() if u == UF else None


def reason(data, lk=lookup):
    try:
        W.check_binding_request(data, lk)
    except W.StunError as e:
        return e.reason
    return "ok"


class StunParser(unittest.TestCase):
    def test_valid_and_with_fingerprint(self):
        self.assertEqual(reason(build()), "ok")
        self.assertEqual(reason(build(fingerprint=True)), "ok")
        ufrag, tx = W.check_binding_request(build(tx=b"T" * 12), lookup)
        self.assertEqual((ufrag, tx), (UF, b"T" * 12))

    def test_wrong_password_unknown_ufrag_corrupt_mi(self):
        self.assertEqual(reason(build(pw="x" * 30)), "bad-mi")
        self.assertEqual(reason(build(good_mi=False)), "bad-mi")
        self.assertEqual(reason(build(user="nosuch:" + CLIENT_UF)), "unknown-ufrag")
        self.assertEqual(reason(build(mi=False)), "no-mi")

    def test_not_a_binding_request(self):
        self.assertEqual(reason(build(mtype=0x0101)), "not-request")      # success response
        self.assertEqual(reason(build(mtype=0x0011)), "not-request")      # indication

    def test_truncated_at_every_length(self):
        m = build(fingerprint=True)
        for n in range(0, len(m)):
            self.assertNotEqual(reason(m[:n]), "ok", n)

    def test_oversize_and_junk(self):
        self.assertEqual(reason(b"\0" * (W.MAX_STUN + 1)), "oversize")
        self.assertEqual(reason(build() + b"\0\0\0\0"), "bad-length")
        for blob in (b"", b"GET / HTTP/1.1\r\n\r\n", os.urandom(100), b"\x00\x01" + b"\0" * 30, b"\xff" * 40):
            self.assertNotEqual(reason(blob), "ok")
        # leading bits must be zero, cookie must match
        m = bytearray(build()); m[0] |= 0x40
        self.assertEqual(reason(bytes(m)), "not-stun")
        m = bytearray(build()); m[4] ^= 1
        self.assertEqual(reason(bytes(m)), "not-stun")

    def test_length_field_lies(self):
        m = bytearray(build()); m[2:4] = struct.pack(">H", struct.unpack(">H", m[2:4])[0] + 4)
        self.assertEqual(reason(bytes(m)), "bad-length")
        m = bytearray(build()); m[2:4] = struct.pack(">H", 7)
        self.assertEqual(reason(bytes(m)), "bad-length")

    def test_attribute_overruns(self):
        tx = os.urandom(12)
        bad = struct.pack(">HH", 0x0024, 400) + b"\0" * 8          # claims 400 bytes, carries 8
        m = struct.pack(">HHI", 1, len(bad), W.MAGIC) + tx + bad
        self.assertEqual(reason(m), "truncated-attr")
        m = struct.pack(">HHI", 1, 4, W.MAGIC) + tx + struct.pack(">HH", 0x0024, 0)[:3] + b"\0"   # a header cut short but length-aligned
        self.assertNotEqual(reason(m), "ok")

    def test_duplicate_attributes_and_order(self):
        u = struct.pack(">HH", W.ATTR_USERNAME, 3) + b"a:b\0"
        self.assertEqual(reason(build(extra_before=u)), "dup-attr")
        self.assertEqual(reason(build(extra_after=struct.pack(">HH", 0x0024, 4) + b"abcd")), "attr-after-mi")
        self.assertEqual(reason(build(extra_after=struct.pack(">HH", W.ATTR_USERNAME, 4) + b"abcd")), "dup-attr")
        many = b"".join(struct.pack(">HH", 0x0024, 4) + b"abcd" for _ in range(W.MAX_ATTRS + 1))
        self.assertEqual(reason(build(extra_before=many)), "too-many-attrs")

    def test_username_rules(self):
        self.assertEqual(reason(build(user="x")), "bad-username")
        self.assertEqual(reason(build(user="a" * 200 + ":b")), "bad-username")
        self.assertEqual(reason(build(user=UF)), "bad-username")                   # no ':'
        self.assertEqual(reason(build(user="bad ufrag:zz")), "bad-username")
        self.assertEqual(reason(build(user="é:zzzz")), "bad-username")
        # a check with no USERNAME at all
        tx = os.urandom(12)
        self.assertEqual(reason(struct.pack(">HHI", 1, 0, W.MAGIC) + tx), "no-username")

    def test_fingerprint_must_be_right_and_last(self):
        self.assertEqual(reason(build(fingerprint=True, good_fp=False)), "bad-fingerprint")

    def test_mi_length_must_be_20(self):
        tx = os.urandom(12)
        u = struct.pack(">HH", W.ATTR_USERNAME, 8) + (UF + ":").encode()[:8]
        a = u + struct.pack(">HH", W.ATTR_MESSAGE_INTEGRITY, 8) + b"\0" * 8
        self.assertEqual(reason(struct.pack(">HHI", 1, len(a), W.MAGIC) + tx + a), "bad-mi")

    def test_random_bytes_never_raise_anything_else(self):
        rnd = random.Random(7)
        base = build(fingerprint=True)
        for _ in range(3000):
            m = bytearray(base)
            for _k in range(rnd.randint(1, 4)):
                m[rnd.randrange(len(m))] = rnd.randrange(256)
            if rnd.random() < 0.3:
                m = m[:rnd.randrange(len(m) + 1)]
            try:
                W.check_binding_request(bytes(m), lookup)
            except W.StunError:
                pass

    def test_mi_compare_is_constant_time_call(self):
        src = open(os.path.join(SRC, "webrtc", "edy_rdp_webrtc.py")).read()
        self.assertIn("hmac.compare_digest", src)
        self.assertNotRegex(src, r"==\s*bytes\(data\[mi_off")


class Validators(unittest.TestCase):
    def test_ufrag_pwd(self):
        self.assertTrue(W.valid_ufrag("abcd")); self.assertFalse(W.valid_ufrag("abc")); self.assertFalse(W.valid_ufrag("ab cd"))
        self.assertFalse(W.valid_ufrag("a" * 257)); self.assertFalse(W.valid_ufrag(None)); self.assertFalse(W.valid_ufrag("ab:cd"))
        self.assertTrue(W.valid_pwd("a" * 22)); self.assertFalse(W.valid_pwd("a" * 21)); self.assertFalse(W.valid_pwd("a" * 21 + "\n"))

    def test_ports_addresses_nets(self):
        self.assertTrue(W.valid_port(34900) and W.valid_port(34963))
        for p in (34899, 34964, 0, "34900", True, None, 34900.0):
            self.assertFalse(W.valid_port(p), p)
        self.assertEqual(str(W.ipv4("::ffff:172.16.0.11")), "172.16.0.11")
        self.assertIsNone(W.ipv4("::1")); self.assertIsNone(W.ipv4("1.2.3")); self.assertIsNone(W.ipv4(5))
        self.assertEqual(W.parse_addrs("192.168.2.14, 172.16.0.1,100.64.0.1"), ["192.168.2.14", "172.16.0.1", "100.64.0.1"])
        for bad in ("127.0.0.1", "0.0.0.0", "10.251.79.1", "1.2.3.4;reboot", "169.254.1.1", "224.0.0.1", "::1", "192.168.2.14,x"):
            self.assertIsNone(W.parse_addrs(bad), bad)
        self.assertEqual(W.parse_addrs(""), [])
        self.assertTrue(W.parse_nets(W.DEFAULT_CLIENT_NETS))
        for bad in ("8.8.8.0/24", "0.0.0.0/0", "10.0.0.0/7", "127.0.0.0/8", "1.1.1.1", "fd00::/8"):
            self.assertIsNone(W.parse_nets(bad), bad)


def free_port_range(n=8):
    """A run of n free UDP ports on 127.0.0.2 and 127.0.0.1 (ports are asked for explicitly, so look for a clear block)."""
    for base in range(46100, 47000, 16):
        socks = []
        try:
            for p in range(base, base + n):
                for a in ("127.0.0.1", "127.0.0.2"):
                    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind((a, p)); socks.append(s)
            return base
        except OSError:
            continue
        finally:
            for s in socks:
                s.close()
    raise RuntimeError("no free port block")


class Clock:
    def __init__(self): self.t = 1000.0
    def __call__(self): return self.t


class ForwarderTest(unittest.IsolatedAsyncioTestCase):
    """The forwarder on loopback: 127.0.0.2 is the 'LAN address', 127.0.0.3 the client, 127.0.0.1 the host-only address (Selkies)."""

    async def asyncSetUp(self):
        self.base = free_port_range()
        self.clock = Clock()
        self.fwd = F.Forwarder(["127.0.0.2"], [ipaddress.ip_network("127.0.0.0/8")], internal="127.0.0.1", port_min=self.base, port_max=self.base + 7, now=self.clock)
        self.port = self.base
        self.upstream_rx = []
        loop = asyncio.get_running_loop()
        outer = self

        class Sel(asyncio.DatagramProtocol):
            def connection_made(s, tr): s.tr = tr
            def datagram_received(s, d, a):
                outer.upstream_rx.append(d)
                s.tr.sendto(b"REPLY:" + d[:8], a)
        self.sel_tr, _ = await loop.create_datagram_endpoint(Sel, local_addr=("127.0.0.1", self.port))
        self.clients = []

    async def asyncTearDown(self):
        for p in list(self.fwd.sessions):
            self.fwd.release(p)
        self.sel_tr.close()
        for c in self.clients:
            c.close()
        await asyncio.sleep(0.05)

    def client(self, src="127.0.0.3"):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind((src, 0)); s.setblocking(False)
        self.clients.append(s)
        return s

    async def reg(self, **kw):
        req = dict(port=self.port, listen="127.0.0.2", client="127.0.0.3", ufrag=UF, pwd=PW, ttl=600)
        req.update(kw)
        return await self.fwd.register(req)

    async def rx(self, s, wait=0.3):
        loop = asyncio.get_running_loop()
        try:
            return await asyncio.wait_for(loop.sock_recv(s, 4096), wait)
        except asyncio.TimeoutError:
            return None

    async def test_register_validation(self):
        self.assertTrue((await self.reg())["ok"])
        cases = [dict(port=1), dict(port=self.port + 100), dict(port="x"), dict(port=True), dict(listen="127.0.0.9"), dict(listen="0.0.0.0"),
                 dict(client="8.8.8.8"), dict(client="127.0.0.2"), dict(client="nope"), dict(client=None),
                 dict(ufrag="x"), dict(pwd="short"), dict(ufrag=None), dict(ttl=0), dict(ttl="1"), dict(ttl=True)]
        for kw in cases:
            r = await self.reg(**kw)
            self.assertFalse(r["ok"], kw)
        # a port belongs to ONE address and ONE client for its whole life
        self.assertEqual((await self.reg(client="127.0.0.4"))["error"], "conflict")
        self.assertTrue((await self.reg(ufrag="Second00", pwd="Q" * 30))["ok"])

    async def test_hostile_packets_open_nothing_and_get_no_reply(self):
        self.assertTrue((await self.reg())["ok"])
        c = self.client()
        dst = ("127.0.0.2", self.port)
        for pkt in (os.urandom(100), b"GET / HTTP/1.1\r\n\r\n", b"", build(pw="w" * 30), build(good_mi=False), build(user="nosuch:zzzz"), build(mi=False),
                    build(mtype=0x0101), b"\x00" * 3000):
            c.sendto(pkt, dst)
        await asyncio.sleep(0.2)
        self.assertEqual(self.upstream_rx, [])
        self.assertIsNone(await self.rx(c, 0.2))
        sess = self.fwd.sessions[self.port]
        self.assertEqual(len(sess.flows), 0)
        self.assertEqual(self.fwd.total_flows, 0)
        self.assertEqual(sess.drops.get("bad-mi"), 2)
        self.assertEqual(sess.drops.get("unknown-ufrag"), 1)

    async def test_valid_check_opens_a_flow_and_relays_both_ways(self):
        self.assertTrue((await self.reg())["ok"])
        c = self.client()
        first = build(tx=b"A" * 12)
        c.sendto(first, ("127.0.0.2", self.port))
        r = await self.rx(c)
        self.assertEqual(r, b"REPLY:" + first[:8])
        self.assertEqual(self.upstream_rx, [first])
        # a mapped source relays anything (media, DTLS), in both directions
        dtls = b"\x16\xfe\xfd" + b"\x00" * 10 + b"media"               # a DTLS record: first byte 22, 13 bytes of header
        c.sendto(dtls, ("127.0.0.2", self.port))
        self.assertEqual(await self.rx(c), b"REPLY:\x16\xfe\xfd\x00\x00\x00\x00\x00")
        self.assertEqual(self.fwd.sessions[self.port].count["accepted"], 1)
        # the replies come FROM the listen address and port (what the browser's ICE agent expects)
        self.assertEqual(c.getsockname()[0], "127.0.0.3")

    async def test_wrong_source_ip_is_dropped_before_any_check(self):
        self.assertTrue((await self.reg())["ok"])
        other = self.client("127.0.0.4")
        other.sendto(build(), ("127.0.0.2", self.port))
        self.assertIsNone(await self.rx(other, 0.3))
        self.assertEqual(self.upstream_rx, [])
        self.assertEqual(self.fwd.sessions[self.port].count["drop_wrong_client"], 1)

    async def test_replay_of_a_check_from_another_source_port_is_refused(self):
        self.assertTrue((await self.reg())["ok"])
        a, b = self.client(), self.client()
        pkt = build(tx=b"R" * 12)
        a.sendto(pkt, ("127.0.0.2", self.port))
        self.assertIsNotNone(await self.rx(a))
        b.sendto(pkt, ("127.0.0.2", self.port))                 # captured and replayed from the same IP, other port
        self.assertIsNone(await self.rx(b, 0.3))
        self.assertEqual(self.fwd.sessions[self.port].count["drop_replay"], 1)
        # a FRESH valid check from the new port (a client that moved) is accepted
        b.sendto(build(tx=b"S" * 12), ("127.0.0.2", self.port))
        self.assertIsNotNone(await self.rx(b))
        self.assertEqual(len(self.fwd.sessions[self.port].flows), 2)

    async def test_packet_during_flow_setup_is_dropped_not_a_crash(self):
        self.assertTrue((await self.reg())["ok"])
        sess = self.fwd.sessions[self.port]
        self.fwd.on_datagram(sess, build(tx=b"1" * 12), ("127.0.0.3", 4001))      # opens the flow (socket not made yet)
        self.fwd.on_datagram(sess, build(tx=b"2" * 12), ("127.0.0.3", 4001))      # arrives before connection_made
        self.assertEqual(sess.count["drop_opening"], 1)
        await asyncio.sleep(0.1)
        self.assertEqual(sess.count["accepted"], 1)

    async def test_noise_from_other_hosts_cannot_lock_out_the_client(self):
        self.assertTrue((await self.reg())["ok"])
        sess = self.fwd.sessions[self.port]
        for i in range(5000):                                    # a LAN host hammering the port: dropped on the source address, before any budget is spent
            self.fwd.on_datagram(sess, os.urandom(60), ("127.0.0.9", 40000 + i % 50))
        self.assertEqual(sess.count["drop_wrong_client"], 5000); self.assertEqual(sess.count["drop_ratelimit"], 0)
        c = self.client()
        c.sendto(build(), ("127.0.0.2", self.port))
        self.assertIsNotNone(await self.rx(c), "the real client's check still gets through")

    async def test_the_clients_own_flood_on_one_port_does_not_starve_its_real_port(self):
        self.assertTrue((await self.reg())["ok"])
        sess = self.fwd.sessions[self.port]
        for i in range(3000):                                    # spoofed packets claiming the client's IP, from one source port
            self.fwd.on_datagram(sess, os.urandom(60), ("127.0.0.3", 9))
        self.assertGreater(sess.count["drop_ratelimit"], 2000)
        c = self.client()                                        # the real client's source port has its own bucket
        c.sendto(build(), ("127.0.0.2", self.port))
        self.assertIsNotNone(await self.rx(c))

    async def test_a_full_flow_table_evicts_the_oldest_quiet_flow(self):
        self.assertTrue((await self.reg())["ok"])
        cs = []
        for i in range(F.MAX_FLOWS_PER_SESSION):
            c = self.client(); cs.append(c); c.sendto(build(), ("127.0.0.2", self.port)); self.assertIsNotNone(await self.rx(c, 0.2))
        late = self.client()
        late.sendto(build(), ("127.0.0.2", self.port))
        self.assertIsNone(await self.rx(late, 0.2), "everything is still fresh: the newcomer waits")
        self.clock.t += F.FLOW_EVICT_IDLE + 1
        late.sendto(build(), ("127.0.0.2", self.port))
        self.assertIsNotNone(await self.rx(late, 0.3), "the oldest quiet flow made room (reconnect churn)")
        self.assertEqual(self.fwd.sessions[self.port].count["evicted_flows"], 1)

    async def test_renew_extends_without_credentials_and_unknown_port_says_so(self):
        self.assertTrue((await self.reg(ttl=100))["ok"])
        self.clock.t += 90
        self.assertEqual(self.fwd.renew(self.port, 100), {"ok": True, "creds": 1})
        self.clock.t += 90; self.fwd.reap()
        self.assertIn(self.port, self.fwd.sessions, "renewed: still registered past the first ttl")
        self.assertEqual(self.fwd.renew(self.port + 1, 100), {"ok": False, "error": "unknown-port"})
        self.assertEqual(self.fwd.renew(self.port, 0)["error"], "bad-ttl")
        self.assertEqual((await self.fwd.ctl_dispatch({"op": "renew", "port": self.port, "ttl": 50}))["ok"], True)

    # ---- the order of the checks, one test per step (each: the drop counter, nothing forwarded upstream, NO reply) -----------------------------
    async def flow(self):
        """A registered session with one open flow; returns (client socket, session). The first check's reply is consumed."""
        self.assertTrue((await self.reg())["ok"])
        c = self.client(); c.sendto(build(tx=b"F" * 12), ("127.0.0.2", self.port)); self.assertIsNotNone(await self.rx(c))
        self.upstream_rx.clear()
        return c, self.fwd.sessions[self.port]

    async def silent(self, c, pkt, sess, counter, n=1, label=""):
        before = dict(sess.count); up = len(self.upstream_rx)
        c.sendto(pkt, ("127.0.0.2", self.port))
        self.assertIsNone(await self.rx(c, 0.15), "NEVER a reply to a dropped packet: " + label)
        self.assertEqual(sess.count[counter] - before[counter], n, label + " -> " + counter)
        self.assertEqual(len(self.upstream_rx), up, "nothing reached Selkies: " + label)

    async def test_step1_a_port_without_a_live_registration_drops_everything(self):
        c, sess = await self.flow()
        sess.creds.clear()                                           # no credentials left: nobody is expected
        await self.silent(c, b"\x16\xfe\xfd" + b"\0" * 20, sess, "drop_no_registration", label="a known flow with no registration")
        sess.creds[UF] = PW.encode(); self.clock.t += 10 ** 6        # a lapsed registration (reap has not run yet)
        await self.silent(c, build(), sess, "drop_no_registration", label="expired")

    async def test_step2_only_the_registered_client_ip_gets_any_further(self):
        c, sess = await self.flow()
        other = self.client("127.0.0.4")
        await self.silent(other, build(), sess, "drop_wrong_client", label="a valid-looking check from another IP")
        await self.silent(other, b"\x80" + b"\0" * 40, sess, "drop_wrong_client", label="RTP from another IP")
        for _ in range(3000):                                        # and it spends nobody's budget
            self.fwd.on_datagram(sess, os.urandom(40), ("127.0.0.4", 5000))
        self.assertEqual(sess.count["drop_ratelimit"], 0)

    async def test_step3_a_known_flow_carries_only_webrtc_classes_of_sane_length(self):
        c, sess = await self.flow()
        bad_class = {"zrtp 16": b"\x10", "zrtp 19": b"\x13", "turn channel data 64": b"\x40", "turn 79": b"\x4f", "80": b"\x50", "127": b"\x7f", "192": b"\xc0", "255": b"\xff", "4": b"\x04", "15": b"\x0f", "20-1": b"\x00" if False else b"\x0e"}
        for name, b0 in bad_class.items():
            await self.silent(c, b0 + b"\0" * 60, sess, "drop_not_webrtc", label=name)
        for name, pkt in {"empty": b"", "stun short": b"\x00\x01" + b"\0" * 5, "dtls short": b"\x16\xfe\xfd\0\0", "rtp short": b"\x80\x60\0\0"}.items():
            await self.silent(c, pkt, sess, "drop_bad_length", label=name)
        await self.silent(c, b"\x80" + b"\0" * (F.MAX_DATAGRAM + 1), sess, "drop_oversize", label="bigger than any WebRTC datagram")
        # the classes it DOES carry
        for name, pkt in {"dtls 20": b"\x14" + b"\0" * 20, "dtls 63": b"\x3f" + b"\0" * 20, "rtp 128": b"\x80" + b"\0" * 20, "rtcp 191": b"\xbf" + b"\0" * 20}.items():
            n = len(self.upstream_rx); c.sendto(pkt, ("127.0.0.2", self.port)); await self.rx(c, 0.15)
            self.assertEqual(len(self.upstream_rx), n + 1, name + " is forwarded")

    async def test_step4_stun_on_a_known_flow_needs_this_sessions_ufrag_and_a_valid_integrity(self):
        c, sess = await self.flow()
        for name, pkt, reason in (("wrong password", build(pw="w" * 30), "bad-mi"), ("corrupt MI", build(good_mi=False), "bad-mi"), ("another session's ufrag", build(user="Other999:zzzz"), "unknown-ufrag"),
                                  ("no MI", build(mi=False), "no-mi"), ("truncated", build()[:30], "bad-length"), ("bad cookie", b"\x00\x01\x00\x00" + b"\xde\xad\xbe\xef" + b"\0" * 12, "not-stun")):
            b4 = sess.drops.get(reason, 0); up = len(self.upstream_rx)
            c.sendto(pkt, ("127.0.0.2", self.port)); self.assertIsNone(await self.rx(c, 0.15), name)
            self.assertEqual(sess.drops.get(reason, 0), b4 + 1, name); self.assertEqual(len(self.upstream_rx), up, name)
        up = len(self.upstream_rx); c.sendto(build(), ("127.0.0.2", self.port)); self.assertIsNotNone(await self.rx(c)); self.assertEqual(len(self.upstream_rx), up + 1, "a consent check is forwarded")

    async def test_step4_the_clients_signed_responses_to_selkies_checks_pass_and_forged_ones_do_not(self):
        c, sess = await self.flow()
        CPW = "clientpassword0123456789abc"
        def resp(pw, good=True, fp=False):
            tx = os.urandom(12); attrs = struct.pack(">HH", 0x0020, 8) + b"\x00\x01\x21\x12\xa4\x42\x01\x02"      # XOR-MAPPED-ADDRESS
            hdr = struct.pack(">HHI", 0x0101, len(attrs) + 24, W.MAGIC) + tx
            mac = hmac.new(pw.encode(), hdr + attrs, hashlib.sha1).digest()
            if not good: mac = bytes(b ^ 1 for b in mac)
            body = attrs + struct.pack(">HH", W.ATTR_MESSAGE_INTEGRITY, 20) + mac
            if fp:
                h2 = struct.pack(">HHI", 0x0101, len(body) + 8, W.MAGIC) + tx
                body += struct.pack(">HHI", W.ATTR_FINGERPRINT, 4, (binascii.crc32(h2 + body) & 0xFFFFFFFF) ^ W.FINGERPRINT_XOR)
            return struct.pack(">HHI", 0x0101, len(body), W.MAGIC) + tx + body
        before = dict(sess.count)
        c.sendto(resp(CPW), ("127.0.0.2", self.port)); await self.rx(c, 0.1)                 # no client password known yet: not part of the conversation
        self.assertEqual(sess.count["drop_stun_class"] - before["drop_stun_class"], 1)
        self.assertEqual(self.fwd.client_pwd(self.port, "short"), {"ok": False, "error": "bad-credentials"})
        self.assertEqual(self.fwd.client_pwd(self.port + 3, CPW), {"ok": False, "error": "unknown-port"})
        self.assertTrue((await self.fwd.ctl_dispatch({"op": "cpwd", "port": self.port, "pwd": CPW}))["ok"])
        up = len(self.upstream_rx); c.sendto(resp(CPW), ("127.0.0.2", self.port)); await self.rx(c, 0.15); self.assertEqual(len(self.upstream_rx), up + 1, "a signed response is forwarded")
        up = len(self.upstream_rx); c.sendto(resp(CPW, fp=True), ("127.0.0.2", self.port)); await self.rx(c, 0.15); self.assertEqual(len(self.upstream_rx), up + 1, "with a fingerprint too")
        for name, pkt, reason in (("wrong key", resp("w" * 30), "response-bad-mi"), ("corrupt MI", resp(CPW, good=False), "response-bad-mi"),
                                  ("keyed with the SERVER's password", resp(PW), "response-bad-mi"), ("no MI", resp(CPW)[:20 + 12] + b"", "response-bad-length")):
            n = sess.drops.get(reason, 0); up = len(self.upstream_rx)
            c.sendto(pkt, ("127.0.0.2", self.port)); self.assertIsNone(await self.rx(c, 0.12), name)
            self.assertEqual(sess.drops.get(reason, 0), n + 1, name); self.assertEqual(len(self.upstream_rx), up, name)

    async def test_step4_other_stun_classes_are_dropped_and_counted_by_type_only(self):
        c, sess = await self.flow()
        for mt in (0x0111, 0x0011, 0x0101):                          # error response, indication, a success response with no client password known
            await self.silent(c, struct.pack(">HHI", mt, 0, W.MAGIC) + os.urandom(12), sess, "drop_stun_class", label="0x%04x" % mt)
        self.assertEqual(sess.stun_other, {"0x0101": 1, "0x0111": 1, "0x0011": 1})

    async def test_step5_an_unknown_flow_is_opened_only_by_a_valid_signed_request(self):
        self.assertTrue((await self.reg())["ok"]); sess = self.fwd.sessions[self.port]
        c = self.client()
        for name, pkt in (("dtls", b"\x16\xfe\xfd" + b"\0" * 30), ("rtp", b"\x80" + b"\0" * 30), ("unsigned request", build(mi=False)), ("wrong password", build(pw="w" * 30))):
            c.sendto(pkt, ("127.0.0.2", self.port)); self.assertIsNone(await self.rx(c, 0.12), name)
        self.assertEqual(len(sess.flows), 0)
        c.sendto(build(), ("127.0.0.2", self.port)); self.assertIsNotNone(await self.rx(c)); self.assertEqual(len(sess.flows), 1)

    async def test_rate_limits_are_per_source_and_after_the_ip_check(self):
        c, sess = await self.flow()
        flood = ("127.0.0.3", c.getsockname()[1])
        F.FLOW_BURST, F.FLOW_RATE = 60.0, 1.0                         # a small bucket, so the test floods a few hundred packets, not 8000
        self.addCleanup(lambda: (setattr(F, "FLOW_BURST", 8000.0), setattr(F, "FLOW_RATE", 4000.0)))
        for _ in range(int(F.FLOW_BURST) + 500):
            self.fwd.on_datagram(sess, b"\x80" + b"\0" * 20, flood)
        self.assertGreater(sess.count["drop_ratelimit"], 400)
        await asyncio.sleep(0.2)
        # another source port of the same client has its own bucket: its check still opens a flow
        d = self.client(); d.sendto(build(tx=b"G" * 12), ("127.0.0.2", self.port)); self.assertIsNotNone(await self.rx(d), json.dumps([sess.count, sess.drops]))
        # STUN verification on the known flow is rate limited per source too (a flood of signed-looking junk cannot burn the HMAC)
        before = sess.count["drop_ratelimit"]
        e = self.client(); e.sendto(build(tx=b"H" * 12), ("127.0.0.2", self.port)); await self.rx(e)
        self.clock.t += 100
        for _ in range(int(F.SRC_BURST) + 100):
            self.fwd.on_datagram(sess, build(pw="w" * 30), e.getsockname())
        self.assertGreater(sess.count["drop_ratelimit"], before + 50)

    # ---- forged packets never starve genuine checks (the MESSAGE-INTEGRITY is verified before any budget is charged) ------------------------
    @staticmethod
    def response(pw):
        """A Binding success response signed with `pw`, as the browser answers a check Selkies sent."""
        tx = os.urandom(12)
        attrs = struct.pack(">HH", 0x0020, 8) + b"\x00\x01\x21\x12\xa4\x42\x01\x02"
        hdr = struct.pack(">HHI", 0x0101, len(attrs) + 24, W.MAGIC) + tx
        mac = hmac.new(pw.encode(), hdr + attrs, hashlib.sha1).digest()
        return hdr + attrs + struct.pack(">HH", W.ATTR_MESSAGE_INTEGRITY, 20) + mac

    async def forwarded(self, c, pkt, sess):
        before = sess.count["c2s"]
        c.sendto(pkt, ("127.0.0.2", self.port))
        await asyncio.sleep(0.05)
        return sess.count["c2s"] - before

    async def test_forged_checks_from_the_flows_own_source_do_not_starve_its_genuine_checks(self):
        c, sess = await self.flow()
        src = c.getsockname()
        for _ in range(500):                                          # bad signatures, claiming this very source
            self.fwd.on_datagram(sess, build(pw="w" * 30), src)
        self.assertEqual(await self.forwarded(c, build(), sess), 1, "the genuine consent check still passes")
        for _ in range(int(F.FLOW_BURST) + 1000):                     # and far past the flow's own flood guard
            self.fwd.on_datagram(sess, build(good_mi=False), src)
        self.assertEqual(await self.forwarded(c, build(), sess), 1)
        for _ in range(int(F.FLOW_BURST) + 1000):                     # media-looking junk uses up the MEDIA budget, not the checks'
            self.fwd.on_datagram(sess, b"\x80" + b"\0" * 20, src)
        self.assertEqual(await self.forwarded(c, build(), sess), 1)
        self.assertGreater(sess.count["drop_ratelimit"], 1000, "failures past their budget are counted as rate limited")

    async def test_forged_responses_do_not_starve_genuine_ones_even_for_an_older_password(self):
        c, sess = await self.flow()
        src = c.getsockname()
        pwds = ["clientpassword%012d" % i for i in range(F.MAX_CREDS_PER_SESSION)]
        for p in pwds:
            self.assertTrue(self.fwd.client_pwd(self.port, p)["ok"])
        self.assertEqual(await self.forwarded(c, self.response(pwds[3]), sess), 1)      # this flow's key is an OLD one
        for _ in range(2000):
            self.fwd.on_datagram(sess, self.response("w" * 30), src)
        self.assertEqual(await self.forwarded(c, self.response(pwds[3]), sess), 1, "the flow's own key is still tried")
        self.assertEqual(await self.forwarded(c, self.response(pwds[-1]), sess), 1, "and the newest one")
        self.assertEqual(await self.forwarded(c, build(), sess), 1, "and consent checks")

    async def test_forged_packets_before_the_flow_exists_do_not_block_its_first_check(self):
        self.assertTrue((await self.reg())["ok"])
        sess = self.fwd.sessions[self.port]
        c = self.client()
        for _ in range(int(F.UNVERIFIED_BURST) + 500):
            self.fwd.on_datagram(sess, build(pw="w" * 30), c.getsockname())
        c.sendto(build(), ("127.0.0.2", self.port))
        self.assertIsNotNone(await self.rx(c))

    async def test_a_verified_check_repeated_endlessly_is_still_bounded(self):
        c, sess = await self.flow()
        pkt = build()
        for _ in range(int(F.VERIFIED_BURST) + 300):
            self.fwd.on_datagram(sess, pkt, c.getsockname())
        self.assertGreaterEqual(sess.count["drop_ratelimit"], 300)

    # ---- replay: EVERY verified check is remembered, not only a flow's first ----------------------------------------------------------------
    async def test_replay_of_a_later_consent_check_from_another_port_is_refused(self):
        c, sess = await self.flow()
        consent = build(tx=b"c" * 12)
        self.assertEqual(await self.forwarded(c, consent, sess), 1)
        other = self.client()
        other.sendto(consent, ("127.0.0.2", self.port))
        self.assertIsNone(await self.rx(other, 0.3))
        self.assertEqual((sess.count["drop_replay"], len(sess.flows)), (1, 1))
        other.sendto(build(), ("127.0.0.2", self.port))                 # a client that moved (NAT rebinding, reconnect): its FRESH check is accepted
        self.assertIsNotNone(await self.rx(other))

    async def test_replay_is_refused_however_many_checks_came_after_and_a_retransmission_is_not(self):
        c, sess = await self.flow()
        old = build(tx=b"o" * 12)
        self.fwd.on_datagram(sess, old, c.getsockname())
        for i in range(3000):                                          # hours of consent checks
            self.clock.t += 0.01
            self.fwd.on_datagram(sess, build(tx=i.to_bytes(12, "big")), c.getsockname())
        other = self.client()
        other.sendto(old, ("127.0.0.2", self.port))
        self.assertIsNone(await self.rx(other, 0.3))
        self.assertEqual(sess.count["drop_replay"], 1)
        self.clock.t += F.IDLE_SECONDS + 1
        self.fwd.reap()                                                # the flow idled out; the same source retransmits the same check
        self.assertEqual(len(sess.flows), 0)
        c.sendto(old, ("127.0.0.2", self.port))
        await asyncio.sleep(0.1)
        self.assertEqual(len(sess.flows), 1, "a retransmission from the same source is not a replay")
        self.assertLessEqual(len(sess.seen.bits), 1 << 18, "constant memory")

    # ---- the status reply stays under the broker's 64 KiB control limit -----------------------------------------------------------------------
    async def test_status_stays_small_whatever_stun_types_arrive(self):
        c, sess = await self.flow()
        for mt in range(2, 1024):
            self.fwd.on_datagram(sess, struct.pack(">HHI", mt, 0, W.MAGIC) + os.urandom(12), c.getsockname())
        self.assertLessEqual(len(sess.stun_other), getattr(F, "STUN_OTHER_KEYS", 8) + 1)
        self.assertEqual(sum(sess.stun_other.values()), sess.count["drop_stun_class"], "nothing is lost: the rest is 'other'")
        for k in sess.count:                                           # the worst reply: every session as full as this one, with huge numbers
            sess.count[k] = 10 ** 15
        one = self.fwd.status()["sessions"][str(self.port)]
        worst = {"ok": True, "sessions": {str(34900 + i): one for i in range(F.MAX_SESSIONS)}, "total_flows": 96, "max_sessions": 16, "ctl": {}}
        self.assertLess(len(json.dumps(worst, separators=(",", ":"))), 60000)

    async def test_status_shows_every_counter_without_a_secret(self):
        c, sess = await self.flow()
        await self.silent(c, b"\xff" * 30, sess, "drop_not_webrtc")
        c.sendto(build(user=UF + ":cli", pw="w" * 30), ("127.0.0.2", self.port)); await self.rx(c, 0.1)
        st = self.fwd.status(); out = json.dumps(st)
        self.assertIn("drop_not_webrtc", out); self.assertIn("drop_no_registration", out); self.assertIn("bad-mi", out)
        for secret in (PW, UF, "127.0.0.3", "w" * 30):
            self.assertNotIn(secret, out)

    async def test_flow_caps(self):
        self.assertTrue((await self.reg())["ok"])
        got = 0
        for i in range(F.MAX_FLOWS_PER_SESSION + 3):
            c = self.client()
            c.sendto(build(), ("127.0.0.2", self.port))
            got += 1 if await self.rx(c, 0.15) else 0
        self.assertEqual(got, F.MAX_FLOWS_PER_SESSION)
        self.assertGreaterEqual(self.fwd.sessions[self.port].count["drop_flow_cap"], 3)

    async def test_unverified_failures_past_their_budget_are_counted_as_rate_limited(self):
        self.assertTrue((await self.reg())["ok"])
        sess = self.fwd.sessions[self.port]
        c = self.client()
        for _ in range(int(F.UNVERIFIED_BURST) + 200):
            self.fwd.on_datagram(sess, os.urandom(60), ("127.0.0.3", 9))
        self.assertGreaterEqual(sess.count["drop_ratelimit"], 150)
        self.assertEqual(sess.count["accepted"], 0)
        self.clock.t += 5                                        # tokens come back with time
        self.fwd.on_datagram(sess, os.urandom(60), ("127.0.0.3", 9))
        self.assertEqual(sess.count["drop_ratelimit"] >= 150, True)

    async def test_idle_expiry_and_registration_expiry_and_release(self):
        self.assertTrue((await self.reg(ttl=100))["ok"])
        c = self.client()
        c.sendto(build(), ("127.0.0.2", self.port))
        self.assertIsNotNone(await self.rx(c))
        self.clock.t += F.IDLE_SECONDS + 1
        self.fwd.reap()
        sess = self.fwd.sessions[self.port]
        self.assertEqual(len(sess.flows), 0)
        self.assertEqual(self.fwd.total_flows, 0)
        self.clock.t += 200
        self.fwd.reap()
        self.assertNotIn(self.port, self.fwd.sessions)
        # the port can be listened on again afterwards (the socket was really closed)
        self.assertTrue((await self.reg())["ok"])
        self.assertEqual(self.fwd.release(self.port), {"ok": True, "released": True})
        self.assertEqual(self.fwd.release(self.port), {"ok": True, "released": False})
        self.assertEqual(self.fwd.release("x"), {"ok": True, "released": False})

    async def test_registration_ttl_is_capped(self):
        self.assertTrue((await self.reg(ttl=10 ** 9))["ok"])
        self.assertLessEqual(self.fwd.sessions[self.port].expires - self.clock.t, F.MAX_TTL)

    async def test_old_ufrags_are_forgotten_beyond_the_cap(self):
        for i in range(F.MAX_CREDS_PER_SESSION + 4):
            self.assertTrue((await self.reg(ufrag="uf%05d" % i, pwd="p" * 22 + "%08d" % i))["ok"])
        s = self.fwd.sessions[self.port]
        self.assertEqual(len(s.creds), F.MAX_CREDS_PER_SESSION)
        self.assertNotIn("uf00000", s.creds)

    async def test_status_has_no_secret(self):
        self.assertTrue((await self.reg())["ok"])
        c = self.client()
        c.sendto(build(), ("127.0.0.2", self.port))
        await self.rx(c)
        out = json.dumps(self.fwd.status())
        for secret in (PW, UF, "127.0.0.3"):
            self.assertNotIn(secret, out)

    async def test_route_names_our_own_return_address(self):
        f = F.Forwarder(["127.0.0.1"], [ipaddress.ip_network("127.0.0.0/8")], internal="127.0.0.1", port_min=self.base, port_max=self.base + 7)
        self.assertEqual(f.route("127.0.0.5"), {"ok": True, "src": "127.0.0.1"})
        self.assertEqual(f.route("8.8.8.8")["error"], "bad-client")                 # not a private client network: never even asked of the kernel
        self.assertEqual(f.route("nope")["error"], "bad-client")
        f2 = F.Forwarder(["192.168.9.9"], [ipaddress.ip_network("127.0.0.0/8")], internal="127.0.0.1", port_min=self.base, port_max=self.base + 7)
        self.assertEqual(f2.route("127.0.0.5")["error"], "not-listed")              # the route leaves from an address that is not a listed one
        self.assertEqual((await f.ctl_dispatch({"op": "route", "client": "127.0.0.5"}))["src"], "127.0.0.1")

    async def test_session_limit(self):
        f = F.Forwarder(["127.0.0.2"], [ipaddress.ip_network("127.0.0.0/8")], internal="127.0.0.1", port_min=self.base, port_max=self.base + 7, max_sessions=1)
        self.assertTrue((await f.register(dict(port=self.base + 1, listen="127.0.0.2", client="127.0.0.3", ufrag=UF, pwd=PW)))["ok"])
        r = await f.register(dict(port=self.base + 2, listen="127.0.0.2", client="127.0.0.3", ufrag=UF, pwd=PW))
        self.assertEqual(r["error"], "too-many-sessions")
        f.release(self.base + 1)

    async def test_bind_conflict_is_reported_not_swallowed(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind(("127.0.0.2", self.port + 1))
        try:
            r = await self.reg(port=self.port + 1)
            self.assertEqual(r, {"ok": False, "error": "bind"})
        finally:
            s.close()

    async def test_control_socket_refuses_non_root(self):
        if os.geteuid() == 0:
            self.skipTest("running as root")
        d = tempfile.mkdtemp()
        path = os.path.join(d, "c.sock")
        server = await asyncio.start_unix_server(lambda r, w: F.ctl_client(self.fwd, r, w), path=path)
        try:
            r, w = await asyncio.open_unix_connection(path)
            w.write(b'{"op":"status"}\n'); await w.drain()
            try:
                data = await asyncio.wait_for(r.read(100), 2)
            except ConnectionResetError:
                data = b""
            self.assertEqual(data, b"")                           # closed without an answer
            self.assertEqual(self.fwd.global_count["ctl_denied"], 1)
            w.close()
        finally:
            server.close()
            server.close(); await server.wait_closed()
            if os.path.exists(path): os.unlink(path)
            os.rmdir(d)

    async def test_ctl_dispatch_and_bad_input(self):
        self.assertIsNone(self.fwd.handle_ctl(b"not json"))
        self.assertIsNone(self.fwd.handle_ctl(b"[1]"))
        self.assertIsNone(self.fwd.handle_ctl(b'{"op":5}'))
        self.assertEqual((await self.fwd.ctl_dispatch({"op": "nope"}))["error"], "bad-op")
        self.assertTrue((await self.fwd.ctl_dispatch({"op": "status"}))["ok"])
        r = await self.fwd.ctl_dispatch({"op": "register", "port": self.port, "listen": "127.0.0.2", "client": "127.0.0.3", "ufrag": UF, "pwd": PW})
        self.assertTrue(r["ok"])
        self.assertTrue((await self.fwd.ctl_dispatch({"op": "release", "port": self.port}))["released"])


class ConfigTest(unittest.TestCase):
    def test_config_from_env(self):
        a, n = F.config_from_env({"EDY_RDP_WEBRTC_LISTEN_ADDRS": "192.168.2.14,172.16.0.1"})
        self.assertEqual(a, ["192.168.2.14", "172.16.0.1"]); self.assertTrue(n)
        self.assertEqual(F.config_from_env({})[0], [])
        with self.assertRaises(SystemExit):
            F.config_from_env({"EDY_RDP_WEBRTC_LISTEN_ADDRS": "127.0.0.1"})
        with self.assertRaises(SystemExit):
            F.config_from_env({"EDY_RDP_WEBRTC_LISTEN_ADDRS": "", "EDY_RDP_WEBRTC_CLIENT_NETS": "8.8.8.0/24"})


def read(p):
    with open(os.path.join(SRC, p)) as fh:
        return fh.read()


class Consistency(unittest.TestCase):
    """The numbers are written once in webrtc/edy_rdp_webrtc.py and everything else must say the same."""

    def test_nft_file(self):
        nft = read("hardening/edy-rdp-webrtc.nft")
        rng = "%d-%d" % (W.PORT_MIN, W.PORT_MAX)
        self.assertEqual(len(re.findall(r"udp dport " + rng, nft)), 5)
        self.assertIn("ip saddr %s ip daddr %s" % (W.INTERNAL_ADDR, W.INTERNAL_ADDR), nft)
        self.assertIn("ip daddr %s drop" % W.INTERNAL_ADDR, nft)
        self.assertIn("table inet " + W.NFT_TABLE, nft)
        self.assertIn("delete table inet " + W.NFT_TABLE, nft)                  # atomic replace
        rules = [l.strip() for l in nft.split("chain output")[0].splitlines() if l.strip().startswith("udp dport")]
        self.assertTrue(rules[-1].endswith("drop") and rules[-1] == "udp dport %s drop" % rng, "the LAST rule drops the whole range: fail closed")
        self.assertTrue(rules[0].endswith("accept") and 'iif "lo"' in rules[0])
        self.assertIn("policy accept", nft)                                       # it drops only this range
        self.assertIn("set fwd_addrs", nft)
        out = nft.split("chain output", 1)[1]                                      # the SENDER rule: only the forwarder's uid may send to the host-only address
        self.assertIn("type filter hook output", out)
        self.assertRegex(out, r"udp dport %s ip daddr %s meta skuid != @FWD_UID@ drop" % (rng, re.escape(W.INTERNAL_ADDR)))
        self.assertNotRegex(nft, r"elements\s*=")                                  # the set is EMPTY in the file; the loader fills it

    def test_sysctl_reservation_covers_the_range(self):
        sysctl = read("hardening/edy-rdp-headless-sysctl.conf")
        m = re.search(r"ip_local_reserved_ports\s*=\s*(\S+)", sysctl)
        covered = set()
        for part in m.group(1).split(","):
            lo, _, hi = part.partition("-")
            covered.update(range(int(lo), int(hi or lo) + 1))
        self.assertTrue(set(range(W.PORT_MIN, W.PORT_MAX + 1)) <= covered)

    def test_units(self):
        fwd = read("systemd/edy-rdp-webrtc-fwd.service.in")
        net = read("systemd/edy-rdp-webrtc-net.service.in")
        for want in ("User=edy-rdp-webrtc", "Group=edy-rdp-webrtc", "CapabilityBoundingSet=\n", "NoNewPrivileges=yes", "ProtectSystem=strict", "ProtectHome=yes", "PrivateDevices=yes",
                     "PrivateTmp=yes", "RestrictAddressFamilies=AF_INET AF_UNIX", "MemoryDenyWriteExecute=yes", "SystemCallFilter=@system-service",
                     "IPAddressDeny=any", "RuntimeDirectory=edy-rdp-webrtc", "RuntimeDirectoryMode=0700", "ProtectKernelTunables=yes", "RestrictNamespaces=yes",
                     "LockPersonality=yes", "Restart=on-failure"):
            self.assertIn(want, fwd, want)
        self.assertNotRegex(fwd, r"(?m)^User=root"); self.assertNotIn("DynamicUser", "".join(l for l in fwd.splitlines() if not l.startswith("#")))
        self.assertNotRegex(fwd, r"(?m)^AmbientCapabilities=\S")
        self.assertIn("Requires=%s" % W.NET_UNIT, fwd)
        self.assertIn("IPAddressAllow=", fwd)
        self.assertNotIn("0.0.0.0/0", fwd)
        self.assertIn("Type=oneshot", net); self.assertIn("RemainAfterExit=yes", net)
        for verb in ("start", "reload", "stop"):
            self.assertIn("edy-rdp-webrtc-net %s" % verb, net)
        self.assertEqual(W.RUNTIME_DIR, "/run/edy-rdp-webrtc")

    def test_installer_lists_and_deploy_flag(self):
        inst = read("install.sh")
        for item in ("webrtc/edy_rdp_webrtc_fwd.py:edy-rdp-webrtc-fwd", "webrtc/edy-rdp-webrtc-net.sh:edy-rdp-webrtc-net", "webrtc/edy_rdp_webrtc.py:edy_rdp_webrtc.py",
                     "edy-rdp-webrtc-net.service", "edy-rdp-webrtc-fwd.service", "hardening/edy-rdp-webrtc.nft:/etc/nftables.d/edy-rdp-webrtc.nft"):
            self.assertIn(item, inst, item)
        dep = read("deploy.sh")
        self.assertIn("--with-webrtc)", dep)
        self.assertRegex(dep, r"--all\)\s+WITH_USERS=1; WITH_DEPS=1; WITH_IMAGE=1; WITH_UNITS=1; shift")      # --all does NOT include --with-webrtc
        self.assertIn("enable_webrtc", dep)
        self.assertIn("EDY_RDP_WEBRTC_LISTEN_ADDRS", dep)
        for unit in ("edy-rdp-webrtc-net.service", "edy-rdp-webrtc-fwd.service"):
            self.assertNotIn(unit, "".join(l for l in dep.splitlines() if "WITH_UNITS" in l))

    def test_envdefault(self):
        env = read(".envdefault")
        self.assertRegex(env, r"(?m)^EDY_RDP_WEBRTC_LISTEN_ADDRS=$")             # off by default
        self.assertIn("EDY_RDP_WEBRTC_CLIENT_NETS", env)

    def test_constants_in_the_net_script(self):
        sh = read("webrtc/edy-rdp-webrtc-net.sh")
        self.assertIn("edywrtc0", sh); self.assertIn(W.INTERNAL_ADDR, sh); self.assertEqual(W.INTERNAL_IFACE, "edywrtc0")
        self.assertIn('TABLE="inet %s"' % W.NFT_TABLE, sh)
        self.assertTrue(subprocess.run(["bash", "-n", os.path.join(SRC, "webrtc/edy-rdp-webrtc-net.sh")]).returncode == 0)


def shell_function(src, name):
    m = re.search(r"(?ms)^%s\(\) \{.*?^\}\n" % re.escape(name), src)
    return m.group(0) if m else ""


class DeployWebRtc(unittest.TestCase):
    """deploy.sh --with-webrtc: bad settings stop it before anything changes; a failure while enabling does not skip the rest."""

    def staged(self, envtext):
        d = tempfile.mkdtemp()
        root = os.path.join(d, "root", "opt", "cockpit-guac-rdp")
        os.makedirs(root)
        with open(os.path.join(root, ".env"), "w") as fh:
            fh.write(envtext)
        r = subprocess.run(["bash", os.path.join(SRC, "deploy.sh"), "--with-webrtc"], env=dict(os.environ, DESTDIR=os.path.join(d, "root"), JOURNAL_STREAM="t"),
                           capture_output=True, text=True, timeout=600)
        return r, root

    def test_bad_listen_addresses_stop_the_deploy_in_preflight(self):
        base = read(".envdefault")
        for value, extra in (("", ""), ("127.0.0.1", ""), ("192.168.2.14,nonsense", ""), ("10.251.79.1", ""), ("192.168.2.14", "8.8.8.0/24")):
            with self.subTest(addrs=value, nets=extra):
                env = re.sub(r"(?m)^EDY_RDP_WEBRTC_LISTEN_ADDRS=.*$", "EDY_RDP_WEBRTC_LISTEN_ADDRS=" + value, base)
                if extra:
                    env += "EDY_RDP_WEBRTC_CLIENT_NETS=%s\n" % extra
                r, root = self.staged(env)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("EDY_RDP_WEBRTC_" + ("CLIENT_NETS" if extra else "LISTEN_ADDRS"), r.stderr)
                self.assertIn("Nothing was changed", r.stderr)
                self.assertEqual(os.listdir(root), [".env"], "nothing was copied or swapped")

    def test_a_failure_while_enabling_does_not_skip_the_firewall_refresh_or_the_later_steps(self):
        dep = read("deploy.sh")
        d = tempfile.mkdtemp()
        env = os.path.join(d, ".env")
        with open(env, "w") as fh:
            fh.write("EDY_RDP_WEBRTC_LISTEN_ADDRS=192.168.2.14\n")
        stubs = "".join("%s() { echo CALL %s; }\n" % (n, n) for n in
                        ("preflight", "copy_declared_payload_into", "remove_old_payload", "run_depsnapshot", "install_deps", "migrate_legacy_env", "migrate_group_rename",
                         "migrate_shadow_group_rename", "migrate_pulse_auto_defaults", "create_users", "ensure_shadow_group", "pull_image", "ensure_acl_tools",
                         "install_selkies", "enable_selkies", "refresh_active_webrtc", "refresh_active_firewall"))
        script = ("set -Eeuo pipefail\n" + stubs
                  + "install() { :; }; mv() { :; }; ln() { :; }; getent() { return 0; }\n"
                  + "systemctl() { [[ \"$*\" != 'restart edy-rdp-webrtc-fwd.service' ]]; }\n"
                  + "env_get() { echo 192.168.2.14; }\n"
                  + "".join(shell_function(dep, n) for n in ("enable_webrtc", "do_deploy"))
                  + "".join(l + "\n" for l in dep.splitlines() if re.match(r"(say|ok|warn|die|step)\(\)", l))
                  + "D=''; ROOT_D=%s; NEW=$ROOT_D/payload-x; VERSION=x; ENVF=%s; PROJECT=p; ROOT=$ROOT_D; SELF=deploy.sh; RELAY_GROUP=g; KEEP=2; OWN=()\n" % (d, env)
                  + "WITH_WEBRTC=1; WITH_UNITS=0; WITH_DEPS=0; WITH_USERS=0; WITH_IMAGE=0; WITH_SELKIES=0; WITH_ALRD=0\n"
                  + "mkdir -p $ROOT_D/payload; printf '#!/bin/sh\\n' > $ROOT_D/payload/install.sh; chmod +x $ROOT_D/payload/install.sh\n"
                  + "systemd-tmpfiles() { :; }\ndo_deploy\n")
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60)
        out = r.stdout + r.stderr
        self.assertNotEqual(r.returncode, 0, out)
        self.assertIn("CALL refresh_active_firewall", out)
        self.assertIn("CALL run_depsnapshot", out.split("CALL refresh_active_firewall", 1)[1], "the later steps ran")
        self.assertIn("could not start edy-rdp-webrtc-fwd.service", out)
        self.assertNotIn("Nothing was enabled", out)
        self.assertNotIn("DEPLOY OK", out)


class NetScript(unittest.TestCase):
    """webrtc/edy-rdp-webrtc-net.sh with `ip` and `nft` replaced by recorders: what it would run, and what it refuses."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.log = os.path.join(self.d, "log")
        for name in ("ip", "nft"):
            p = os.path.join(self.d, name)
            with open(p, "w") as fh:
                fh.write('#!/bin/bash\necho "%s $*" >> "%s"\n[ "%s" = nft ] && [ "$1" = "-f" ] && { echo "STDIN:"; cat; } >> "%s"\nexit 0\n' % (name, self.log, name, self.log))
            os.chmod(p, 0o755)
        self.rules = os.path.join(self.d, "r.nft")
        with open(self.rules, "w") as fh:
            fh.write("table inet edy_rdp_webrtc\n# uid @FWD_UID@\n")

    def run_net(self, verb, addrs, extra_env=None):
        env = dict(os.environ, NFT=os.path.join(self.d, "nft"), IP=os.path.join(self.d, "ip"), EDY_RDP_WEBRTC_NFT=self.rules, EDY_RDP_WEBRTC_LISTEN_ADDRS=addrs)
        env.setdefault("EDY_RDP_WEBRTC_FWD_UID", "4242") if not extra_env else None
        env.update(extra_env or {})
        return subprocess.run(["bash", os.path.join(SRC, "webrtc/edy-rdp-webrtc-net.sh"), verb], env=env, capture_output=True, text=True)

    def logtext(self):
        return open(self.log).read() if os.path.exists(self.log) else ""

    def test_start_loads_table_first_then_interface(self):
        r = self.run_net("start", "192.168.2.14, 172.16.0.1")
        self.assertEqual(r.returncode, 0, r.stderr)
        t = self.logtext()
        self.assertIn("add element inet edy_rdp_webrtc fwd_addrs { 192.168.2.14,172.16.0.1 }", t)
        self.assertLess(t.index("nft -f"), t.index("link add edywrtc0 type dummy") if "link add edywrtc0 type dummy" in t else 10 ** 9)
        self.assertIn("-4 addr replace 10.251.79.1/32 dev edywrtc0", t)
        self.assertIn("link set edywrtc0 up", t)

    def test_the_senders_uid_is_written_into_the_rule_and_a_missing_account_refuses(self):
        r = self.run_net("start", "192.168.2.14")
        self.assertEqual(r.returncode, 0, r.stderr); self.assertIn("# uid 4242", self.logtext())
        os.unlink(self.log)
        r = self.run_net("start", "192.168.2.14", {"EDY_RDP_WEBRTC_FWD_UID": "", "EDY_RDP_WEBRTC_USER": "no-such-account-xyz"})
        self.assertNotEqual(r.returncode, 0); self.assertIn("no account", r.stderr); self.assertEqual(self.logtext(), "", "nothing was loaded: fail closed")
        os.unlink(self.log) if os.path.exists(self.log) else None
        for bad in ("12 ; reboot", "-1", "abc"):
            r = self.run_net("start", "192.168.2.14", {"EDY_RDP_WEBRTC_FWD_UID": bad})
            self.assertNotEqual(r.returncode, 0, bad)

    def test_empty_list_leaves_the_set_empty(self):
        r = self.run_net("start", "")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("add element", self.logtext())

    def test_bad_addresses_are_refused_before_anything_runs(self):
        for bad in ("1.2.3.4;reboot", "192.168.2.14,$(id)", "10.251.79.1", "127.0.0.1", "300.1.1.1", "1.2.3", "::1", "169.254.1.1"):
            if os.path.exists(self.log):
                os.unlink(self.log)
            r = self.run_net("start", bad)
            self.assertNotEqual(r.returncode, 0, bad)
            self.assertEqual(self.logtext(), "", bad)

    def test_stop_and_reload(self):
        self.assertEqual(self.run_net("stop", "").returncode, 0)
        t = self.logtext()
        self.assertIn("delete table inet edy_rdp_webrtc", t); self.assertIn("link del edywrtc0", t)
        os.unlink(self.log)
        self.assertEqual(self.run_net("reload", "172.16.0.1").returncode, 0)
        self.assertNotIn("link add", self.logtext())


if __name__ == "__main__":
    unittest.main()
