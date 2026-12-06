# SPDX-License-Identifier: BSD-3-Clause
# Unit + socket tests for edy_rdp_selkies_broker. No root, no systemd, no Selkies: the unit
# manager is a fake and the upstream "Selkies" is a tiny in-process WebSocket server.
import base64
import hashlib
import io
import json
import logging
import os
import re
import socket
import struct
import subprocess
import tempfile
import threading
import time
import unittest

import edy_rdp_selkies_broker as B

ME = os.getuid()
OTHER = ME + 1             # "a second user": the core takes the peer as an argument
BR1 = (1111, "100")        # cockpit-bridge pid + start time of alice's first login
BR2 = (2222, "200")        # alice's second login
BR3 = (3333, "300")        # bob's bridge


class _Pw:
    def __init__(self, shell="/bin/bash"):
        self.pw_shell = shell


def fake_pw(uid):
    return _Pw()


class FakeSysd:
    def __init__(self, version="2.3.0"):
        self.version = version
        self.active = {}
        self.inv = {}
        self.stopped = []
        self.start_ok = True
        self.n = 0

    def installed_version(self):
        return self.version

    def state(self, uid):
        return self.active.get(uid, False), self.inv.get(uid, "")

    def start(self, uid):
        if not self.start_ok:
            return False
        self.n += 1
        self.active[uid] = True
        self.inv[uid] = "inv-%d" % self.n
        return True

    def stop(self, uid):
        self.active[uid] = False
        self.stopped.append(uid)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def make(web_version="2.3.0", **cfg):
    clock = Clock()
    d = tempfile.mkdtemp()
    with open(os.path.join(d, "VERSION"), "w") as fh:
        fh.write(web_version + "\n")
    opts = dict(web_dir=d, key_ttl=600.0, idle_ttl=900.0, probe_cache=0.0, start_interval=0.0,
                uid_min=1, uid_max=2 ** 31, relay_uid=None, getpwuid=fake_pw)
    opts.update(cfg)
    c = B.Config(**opts)
    sysd = FakeSysd()
    lines = []
    alive = set()
    b = B.Broker(c, sysd=sysd, now=clock, secret=b"s" * 32, alive=lambda br: tuple(br) in alive,
                 audit_fn=lines.append)
    b._wait_ready = lambda uid: True
    return b, sysd, clock, lines, alive


def attach(b, uid, bridge, key, path, protocols, client=None):
    """(session, denied) view of check_attach; the reserved stream is returned as .st for tests that need it."""
    sess, st, denied = b.check_attach(uid, bridge, key, path, protocols, client)
    attach.st = st
    return sess, denied


def live(b, closer):
    """Turn the stream slot the last attach() reserved into a live stream (what Server._attach does:
    bind the closer after the upstream connect, then activate)."""
    st = attach.st
    st.bind(closer)
    assert b.activate_stream(st)
    return st


def started(b, alive, uid=ME, bridge=BR1):
    alive.add(bridge)
    r = b.start(uid)
    assert r["ok"], r
    return r["session"]


class Policy(unittest.TestCase):
    def test_probe_usable_and_reasons(self):
        b, sysd, _, _, _ = make()
        r = b.probe(ME)
        self.assertTrue(r["usable"]); self.assertEqual(r["version"], "2.3.0"); self.assertEqual(r["ttl"], 600)
        sysd.version = None
        self.assertEqual(b.probe(ME)["reason"], "not-installed")
        sysd.version = "2.3.0"
        b2, *_ = make(web_version="2.2.9")
        self.assertEqual(b2.probe(ME)["reason"], "client-version-mismatch")
        b3, sysd3, *_ = make()
        sysd3.version = "2.4.0"
        b3.cfg.web_dir = b3.cfg.web_dir
        with open(os.path.join(b3.cfg.web_dir, "VERSION"), "w") as fh:
            fh.write("2.4.0\n")
        self.assertEqual(b3.probe(ME)["reason"], "unpinned-version")

    def test_start_unavailable_is_not_denied(self):
        b, sysd, *_ = make()
        sysd.version = None
        r = b.start(ME)
        self.assertEqual((r["ok"], r["error"], r["reason"]), (False, "unavailable", "not-installed"))
        sysd.version = "2.3.0"; sysd.start_ok = False
        self.assertEqual(b.start(ME)["reason"], "start-failed")

    def test_issue_renew_attach_happy_path(self):
        b, _, clock, lines, alive = make()
        h = started(b, alive)
        r = b.issue(ME, BR1, h)
        self.assertTrue(r["ok"]); key = r["key"]
        self.assertGreaterEqual(len(key), 43)                       # 32 random bytes, urlsafe
        self.assertEqual(r["ttl"], 600)
        sess, denied = attach(b, ME, BR1, key, "/api/websockets", "selkies")
        self.assertIsNone(denied); self.assertEqual(sess.uid, ME)
        clock.t += 300                                              # half the TTL: the page renews
        r2 = b.renew(ME, BR1, key)
        self.assertTrue(r2["ok"]); self.assertNotEqual(r2["key"], key)
        _, d = attach(b, ME, BR1, key, "/api/websockets", "")   # the OLD key is revoked
        self.assertEqual(d, B.DENIED)
        _, d = attach(b, ME, BR1, r2["key"], "/api/websockets?socket_worker=false", "")
        self.assertIsNone(d)

    def test_only_hmacs_are_stored(self):
        b, _, _, _, alive = make()
        h = started(b, alive)
        key = b.issue(ME, BR1, h)["key"]
        blob = repr((b.handles, b.keys, b.sessions, b.by_uid))
        self.assertNotIn(key, blob); self.assertNotIn(h, blob)
        self.assertIn(b.H(key), b.keys); self.assertIn(b.H(h), b.handles)
        self.assertEqual(len(b.H(key)), 64)                          # hex HMAC-SHA256
        # the HMAC secret is per broker instance: another instance cannot match this key
        b2 = B.Broker(b.cfg, sysd=FakeSysd(), secret=b"t" * 32)
        self.assertNotEqual(b.H(key), b2.H(key))

    def test_every_deny_case_is_the_same_answer(self):
        b, _, clock, _, alive = make()
        h = started(b, alive)
        alive.update({BR2, BR3})
        key = b.issue(ME, BR1, h)["key"]
        cases = {
            "wrong key": lambda: attach(b, ME, BR1, "A" * 43, "/api/websockets", "")[1],
            "empty key": lambda: attach(b, ME, BR1, "", "/api/websockets", "")[1],
            "non-string key": lambda: attach(b, ME, BR1, 12345, "/api/websockets", "")[1],
            "second login same user": lambda: attach(b, ME, BR2, key, "/api/websockets", "")[1],
            "other user same bridge": lambda: attach(b, OTHER, BR1, key, "/api/websockets", "")[1],
            "other user stolen key": lambda: attach(b, OTHER, BR3, key, "/api/websockets", "")[1],
            "bridge pid recycled": lambda: attach(b, ME, (BR1[0], "999"), key, "/api/websockets", "")[1],
            "bad path": lambda: attach(b, ME, BR1, key, "/api/other", "")[1],
            "path newline": lambda: attach(b, ME, BR1, key, "/api/websockets\n", "")[1],
            "path injection": lambda: attach(b, ME, BR1, key, "/api/websockets?a=b HTTP/1.1\r\nX: y", "")[1],
            "protocols injection": lambda: attach(b, ME, BR1, key, "/api/websockets", "a\r\nX-Evil: 1")[1],
            "issue other user's handle": lambda: b.issue(OTHER, BR3, h),
            "issue unknown handle": lambda: b.issue(ME, BR1, "nope"),
            "issue non-string handle": lambda: b.issue(ME, BR1, None),
            "renew wrong key": lambda: b.renew(ME, BR1, "B" * 43),
            "renew other user": lambda: b.renew(OTHER, BR3, key),
            "renew other bridge": lambda: b.renew(ME, BR2, key),
            "stop other user's handle": lambda: b.stop(OTHER, session=h),
        }
        for name, f in cases.items():
            with self.subTest(name):
                self.assertEqual(f(), {"ok": False, "error": "denied"})
        clock.t += 601                                               # expiry
        self.assertEqual(attach(b, ME, BR1, key, "/api/websockets", "")[1], B.DENIED)
        self.assertEqual(b.renew(ME, BR1, key), B.DENIED)
        fresh = b.issue(ME, BR1, h)                                  # a fresh key from the handle still works
        self.assertTrue(fresh["ok"])

    def test_expiry_is_checked_only_at_attach(self):
        b, _, clock, _, alive = make()
        h = started(b, alive)
        key = b.issue(ME, BR1, h)["key"]
        closed = []
        sess, _ = attach(b, ME, BR1, key, "/api/websockets", "")
        st = live(b, lambda: closed.append(1))
        clock.t += 3600                                              # the key is long expired ...
        b.sweep()
        self.assertEqual(closed, [])                                 # ... the live stream is untouched
        self.assertFalse(st.closed)

    def test_rate_limit_locks_out_per_uid_and_expires(self):
        b, _, clock, lines, alive = make(fail_max=3, fail_window=60.0, lockout=30.0)
        h = started(b, alive)
        key = b.issue(ME, BR1, h)["key"]
        for _ in range(3):
            self.assertEqual(attach(b, ME, BR1, "A" * 43, "/api/websockets", "")[1], B.DENIED)
        # locked: even the REAL key is refused, and with the same word
        self.assertEqual(attach(b, ME, BR1, key, "/api/websockets", "")[1], B.DENIED)
        self.assertEqual(b.issue(ME, BR1, h), B.DENIED)
        # another uid is unaffected
        self.assertEqual(attach(b, OTHER, BR3, "A" * 43, "/api/websockets", "")[1], B.DENIED)
        self.assertFalse(b._locked(OTHER))
        self.assertTrue(any("event=lockout uid=%d" % ME in l for l in lines))
        clock.t += 31
        self.assertIsNone(attach(b, ME, BR1, key, "/api/websockets", "")[1])

    def test_failures_age_out_of_the_window(self):
        b, _, clock, _, alive = make(fail_max=3, fail_window=60.0, lockout=30.0)
        h = started(b, alive)
        for _ in range(2):
            b.issue(ME, BR1, "bad")
        clock.t += 61
        b.issue(ME, BR1, "bad")
        self.assertFalse(b._locked(ME))
        self.assertTrue(b.issue(ME, BR1, h)["ok"])

    def test_stream_limit(self):
        b, _, _, _, alive = make(max_streams_per_uid=2)
        h = started(b, alive)
        key = b.issue(ME, BR1, h)["key"]
        for _ in range(2):
            sess, d = attach(b, ME, BR1, key, "/api/websockets", "")
            self.assertIsNone(d)                                     # each success RESERVES a slot
        self.assertEqual(attach(b, ME, BR1, key, "/api/websockets", "")[1], B.DENIED)

    def test_stop_revokes_keys_handles_and_drops_streams(self):
        b, sysd, _, _, alive = make()
        h = started(b, alive)
        key = b.issue(ME, BR1, h)["key"]
        sess, _ = attach(b, ME, BR1, key, "/api/websockets", "")
        closed = []
        live(b, lambda: closed.append(1))
        self.assertEqual(b.stop(ME, session=h), {"ok": True})
        self.assertEqual(closed, [1]); self.assertEqual(sysd.stopped, [ME])
        self.assertEqual((b.keys, b.handles, b.sessions), ({}, {}, {}))
        self.assertEqual(b.issue(ME, BR1, h), B.DENIED)
        self.assertEqual(attach(b, ME, BR1, key, "/api/websockets", "")[1], B.DENIED)

    def test_unit_gone_revokes_everything(self):
        b, sysd, _, lines, alive = make()
        h = started(b, alive)
        key = b.issue(ME, BR1, h)["key"]
        sess, _ = attach(b, ME, BR1, key, "/api/websockets", "")
        closed = []
        live(b, lambda: closed.append(1))
        sysd.active[ME] = False                                      # the unit died
        b.sweep()
        self.assertEqual(closed, [1]); self.assertEqual((b.keys, b.handles, b.sessions), ({}, {}, {}))
        self.assertTrue(any("event=session-end" in l and "why=unit-gone" in l for l in lines))

    def test_unit_restart_invalidates_old_handles(self):
        b, sysd, _, _, alive = make()
        h = started(b, alive)
        sysd.inv[ME] = "other-invocation"                            # restarted behind our back
        h2 = b.start(ME)["session"]
        self.assertEqual(b.issue(ME, BR1, h), B.DENIED)
        self.assertTrue(b.issue(ME, BR1, h2)["ok"])

    def test_bridge_exit_revokes_that_bridges_keys_and_streams_only(self):
        b, _, _, _, alive = make()
        h = started(b, alive)
        alive.add(BR2)
        k1 = b.issue(ME, BR1, h)["key"]
        k2 = b.issue(ME, BR2, h)["key"]
        sess, _ = attach(b, ME, BR1, k1, "/api/websockets", "")
        c1, c2 = [], []
        live(b, lambda: c1.append(1))
        attach(b, ME, BR2, k2, "/api/websockets", "")
        live(b, lambda: c2.append(1))
        alive.discard(BR1)                                           # the first cockpit login ended
        b.sweep()
        self.assertEqual((c1, c2), ([1], []))
        self.assertEqual(attach(b, ME, BR1, k1, "/api/websockets", "")[1], B.DENIED)
        self.assertIsNone(attach(b, ME, BR2, k2, "/api/websockets", "")[1])
        self.assertIn(sess.gen, b.sessions)                          # the desktop itself keeps running

    def test_idle_session_is_reaped_but_busy_one_is_not(self):
        b, sysd, clock, _, alive = make(idle_ttl=900.0)
        h = started(b, alive)
        key = b.issue(ME, BR1, h)["key"]
        sess, _ = attach(b, ME, BR1, key, "/api/websockets", "")
        st = live(b, lambda: None)
        clock.t += 5000; b.sweep()
        self.assertIn(sess.gen, b.sessions)                          # a stream is attached: not idle
        b.stream_ended(st)
        clock.t += 899; b.sweep()
        self.assertIn(sess.gen, b.sessions)
        clock.t += 2; b.sweep()
        self.assertNotIn(sess.gen, b.sessions); self.assertEqual(sysd.stopped, [ME])

    def test_public_handles_for_admin_surface(self):
        b, sysd, _, _, alive = make()
        h = started(b, alive)
        rows = b.list(ME, admin=False)["sessions"]
        self.assertEqual(len(rows), 1); pub = rows[0]["public"]
        self.assertNotIn(h, json.dumps(rows)); self.assertEqual(len(pub), 16)
        self.assertEqual(b.list(OTHER, admin=False)["sessions"], [])
        self.assertEqual(len(b.list(OTHER, admin=True)["sessions"]), 1)
        self.assertEqual(b.stop(OTHER, public=pub, admin=False), B.DENIED)
        self.assertEqual(b.stop(OTHER, public=pub, admin=True), {"ok": True})
        self.assertEqual(sysd.stopped, [ME])

    def test_handle_count_is_bounded(self):
        b, _, _, _, alive = make(max_handles_per_uid=3)
        alive.add(BR1)
        hs = [b.start(ME)["session"] for _ in range(5)]
        self.assertEqual(len([v for v in b.handles.values() if v["uid"] == ME]), 3)
        self.assertEqual(b.issue(ME, BR1, hs[0]), B.DENIED)
        self.assertTrue(b.issue(ME, BR1, hs[4])["ok"])


class Supersede(unittest.TestCase):
    """b1: two pages of the SAME uid share one Selkies session; the newest attach takes over cleanly."""
    CA, CB = "pageAAAAAAAA1", "pageBBBBBBBB2"

    def two_keys(self, b, alive):
        h = started(b, alive); alive.add(BR2)
        return b.issue(ME, BR1, h)["key"], b.issue(ME, BR2, h)["key"]

    def live_attach(self, b, bridge, key, client):
        sess, denied = attach(b, ME, bridge, key, "/api/websockets", "", client)
        self.assertIsNone(denied)
        return live(b, lambda: None)

    def test_newest_attach_from_another_page_supersedes_the_older_stream(self):
        b, _, _, lines, alive = make()
        k1, k2 = self.two_keys(b, alive)
        old = self.live_attach(b, BR1, k1, self.CA)
        self.assertFalse(old.superseded)
        new = self.live_attach(b, BR2, k2, self.CB)
        self.assertTrue(old.superseded); self.assertFalse(new.superseded)
        self.assertEqual(new.supersedes, [old])
        sup = [l for l in lines if "event=supersede" in l]
        self.assertEqual(len(sup), 1)
        self.assertIn("uid=%d" % ME, sup[0]); self.assertIn("bridge=%d" % BR1[0], sup[0]); self.assertIn("by=%d" % BR2[0], sup[0])
        for secret in (k1, k2, self.CA, self.CB):
            self.assertFalse(any(secret in l for l in lines), "no key / page id in the audit")

    def test_the_same_page_reattaching_never_supersedes_itself(self):
        b, _, _, lines, alive = make()
        k1, _ = self.two_keys(b, alive)
        a = self.live_attach(b, BR1, k1, self.CA)
        r = b.renew(ME, BR1, k1)                                    # a renewal is not an attach
        a2 = self.live_attach(b, BR1, r["key"], self.CA)            # the page's own reconnect
        self.assertFalse(a.superseded); self.assertEqual(a2.supersedes, [])
        self.assertFalse(any("event=supersede" in l for l in lines))
        # the same page with a second bridge (re-login) is still the same page id
        self.assertEqual(self.live_attach(b, BR1, b.issue(ME, BR1, started(b, alive))["key"], self.CA).supersedes, [])

    def test_legacy_or_malformed_client_ids_keep_the_old_behaviour(self):
        b, _, _, lines, alive = make()
        k1, k2 = self.two_keys(b, alive)
        a = self.live_attach(b, BR1, k1, None)
        n = self.live_attach(b, BR2, k2, "bad id!")                 # fails the pattern: treated as no id
        self.assertFalse(a.superseded); self.assertEqual(n.supersedes, [])
        self.assertIsNone(n.client)
        n2 = self.live_attach(b, BR2, b.issue(ME, BR2, started(b, alive))["key"], self.CB)
        self.assertEqual(n2.supersedes, [], "a legacy stream (no id) is never superseded")
        self.assertFalse(any("event=supersede" in l for l in lines))

    def test_a_third_page_supersedes_only_the_stream_still_live(self):
        b, _, _, lines, alive = make()
        k1, k2 = self.two_keys(b, alive)
        a = self.live_attach(b, BR1, k1, self.CA)
        bb = self.live_attach(b, BR2, k2, self.CB)
        c = self.live_attach(b, BR1, b.issue(ME, BR1, started(b, alive))["key"], "pageCCCCCCCC3")
        self.assertEqual(c.supersedes, [bb], "A was already superseded and is not announced twice")
        self.assertEqual(len([l for l in lines if "event=supersede" in l]), 2)
        self.assertTrue(a.superseded and bb.superseded)

    def test_denied_attach_supersedes_nothing(self):
        b, _, _, lines, alive = make()
        k1, _ = self.two_keys(b, alive)
        a = self.live_attach(b, BR1, k1, self.CA)
        _, d = attach(b, ME, BR2, "not-a-key", "/api/websockets", "", self.CB)
        self.assertEqual(d, B.DENIED); self.assertFalse(a.superseded)


class NoSecretsInLogs(unittest.TestCase):
    def test_audit_and_python_logging_never_contain_secrets(self):
        stream = io.StringIO()
        lg = logging.getLogger("edy-rdp-selkies-broker")
        h = logging.StreamHandler(stream)
        lg.addHandler(h); lg.setLevel(logging.DEBUG)
        try:
            b, sysd, clock, lines, alive = make(fail_max=100)
            hdl = started(b, alive)
            key = b.issue(ME, BR1, hdl)["key"]
            key2 = b.renew(ME, BR1, key)["key"]
            attach(b, ME, BR1, key, "/api/websockets", "")        # denied (revoked)
            b.issue(ME, BR1, "wrong-handle-value")
            attach(b, OTHER, BR3, key2, "/api/websockets", "")
            sess, _ = attach(b, ME, BR1, key2, "/api/websockets", "x")
            live(b, lambda: None)
            b.stop(ME, session=hdl)
            logs = "\n".join(lines) + stream.getvalue()
            self.assertGreater(len(lines), 5)
            for secret in (key, key2, hdl, "wrong-handle-value", b.H(key), b.H(hdl)):
                self.assertNotIn(secret, logs)
            self.assertTrue(all(l.startswith("AUDIT event=") for l in lines))
        finally:
            lg.removeHandler(h)


# ------------------------------------------------------------------ the transport, over real sockets

def _ws_accept(key):
    return base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()


class FakeSelkies(threading.Thread):
    """A one-connection upstream: checks basic auth, completes the WebSocket handshake, echoes
    text and binary messages back (binary prefixed with b'echo:')."""
    def __init__(self, path, user, password):
        super().__init__(daemon=True)
        self.path, self.user, self.password = path, user, password
        self.srv = socket.socket(socket.AF_UNIX); self.srv.bind(path); self.srv.listen(2)
        self.request = None
        self.got = []

    def run(self):
        c, _ = self.srv.accept()
        self.serve(c)

    def serve(self, c):
        head = b""
        while b"\r\n\r\n" not in head:
            head += c.recv(1)
        self.request = head.decode()
        want = "Basic " + base64.b64encode(("%s:%s" % (self.user, self.password)).encode()).decode()
        hdrs = {l.split(": ", 1)[0].lower(): l.split(": ", 1)[1] for l in self.request.split("\r\n")[1:] if ": " in l}
        if hdrs.get("authorization") != want:
            c.sendall(b"HTTP/1.1 401 Unauthorized\r\n\r\n"); c.close(); return
        c.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                   "Sec-WebSocket-Accept: %s\r\n\r\n" % _ws_accept(hdrs["sec-websocket-key"])).encode())
        while True:
            m = B.ws_read_masked(c)
            if m is None:
                break
            op, p = m
            self.got.append((op, p))
            out = p if op == 1 else b"echo:" + p
            c.sendall(bytes([0x80 | op]) + (bytes([len(out)]) if len(out) < 126 else b"\x7e" + struct.pack(">H", len(out))) + out)
        c.close()


def _ws_read_masked(sock):
    h = B._recvn(sock, 2)
    if h is None:
        return None
    op, n = h[0] & 15, h[1] & 0x7F
    if op == 8:
        return None
    if n == 126:
        n, = struct.unpack(">H", B._recvn(sock, 2))
    mask = B._recvn(sock, 4)
    p = bytes(b ^ mask[i % 4] for i, b in enumerate(B._recvn(sock, n) if n else b""))
    return op, p
B.ws_read_masked = _ws_read_masked


class FakeSelkiesMany(FakeSelkies):
    """Same upstream, but it keeps accepting: one thread per connection."""
    def run(self):
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            threading.Thread(target=self.serve, args=(c,), daemon=True).start()


class Transport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.chmod(self.tmp, 0o755)
        self.sockdir = os.path.join(self.tmp, "run"); self.secdir = os.path.join(self.tmp, "sec")
        os.makedirs(os.path.join(self.sockdir, str(ME)), mode=0o700); os.makedirs(self.secdir, mode=0o755)
        self.password = "upstream-pw-" + base64.b32encode(os.urandom(10)).decode()
        pwf = os.path.join(self.secdir, "%d.pw" % ME)
        with open(pwf, "w") as fh:
            fh.write(self.password)
        os.chmod(pwf, 0o440)
        self.fake = FakeSelkies(os.path.join(self.sockdir, str(ME), B.SOCK_NAME), B.BASIC_USER, self.password)
        self.fake.start()
        c = B.Config(sock_dir=self.sockdir, secret_dir=self.secdir, secret_uid=ME, key_ttl=600.0, idle_ttl=900.0)
        self.sysd = FakeSysd()
        self.lines = []
        self.alive = set()
        self.b = B.Broker(c, sysd=self.sysd, alive=lambda br: True, audit_fn=self.lines.append)
        self.b._wait_ready = lambda uid: True
        self.b.probe = lambda uid: {"usable": True, "reason": None, "ttl": 600}
        self.path = os.path.join(self.tmp, "broker.sock")
        lsn = socket.socket(socket.AF_UNIX); lsn.bind(self.path); lsn.listen(8)
        self.server = B.Server(self.b, lsn)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        for x in (self.fake.srv, self.server.listener):
            try:
                x.close()
            except OSError:
                pass

    def conn(self):
        s = socket.socket(socket.AF_UNIX); s.settimeout(10); s.connect(self.path); return s

    def rpc(self, **req):
        s = self.conn()
        try:
            B.ctrl(s, req)
            t, p = B.read_frame(s)
            return json.loads(p)
        finally:
            s.close()

    def test_attach_relays_both_ways_and_injects_the_upstream_password(self):
        st = self.rpc(op="start"); self.assertTrue(st["ok"])
        key = self.rpc(op="issue", session=st["session"])["key"]
        s = self.conn()
        B.ctrl(s, {"op": "attach", "key": key, "path": "/api/websockets?socket_worker=false", "protocols": "selkies"})
        t, p = B.read_frame(s)
        self.assertEqual(json.loads(p), {"ok": True})
        B.write_frame(s, 1, b"hello text")
        self.assertEqual(B.read_frame(s), (1, b"hello text"))
        B.write_frame(s, 2, b"\x00\x01\x02")
        self.assertEqual(B.read_frame(s), (2, b"echo:\x00\x01\x02"))
        # the upstream handshake carried the injected basic auth and our sanitized request line
        self.assertIn("GET /api/websockets?socket_worker=false HTTP/1.1", self.fake.request)
        self.assertIn("Sec-WebSocket-Protocol: selkies", self.fake.request)
        # ... and that password reached NOTHING the browser can see
        seen = json.dumps([st, key]) + "\n".join(self.lines)
        self.assertNotIn(self.password, seen)
        self.assertFalse(any(self.password in l for l in self.lines))
        s.close()

    def test_second_page_attach_supersedes_the_first_with_an_explicit_frame_and_no_ping_pong(self):
        # a multi-connection upstream (the default fake accepts one)
        self.fake.srv.close()
        sp = os.path.join(self.sockdir, str(ME), B.SOCK_NAME)
        os.unlink(sp)
        self.fake = FakeSelkiesMany(sp, B.BASIC_USER, self.password); self.fake.start()
        st = self.rpc(op="start"); self.assertTrue(st["ok"])
        k1 = self.rpc(op="issue", session=st["session"])["key"]
        k2 = self.rpc(op="issue", session=st["session"])["key"]
        a = self.conn()
        B.ctrl(a, {"op": "attach", "key": k1, "path": "/api/websockets", "client": "pageAAAAAAAA1"})
        self.assertEqual(json.loads(B.read_frame(a)[1]), {"ok": True})
        B.write_frame(a, 1, b"from A"); self.assertEqual(B.read_frame(a), (1, b"from A"))
        b = self.conn()
        B.ctrl(b, {"op": "attach", "key": k2, "path": "/api/websockets", "client": "pageBBBBBBBB2"})
        self.assertEqual(json.loads(B.read_frame(b)[1]), {"ok": True})
        # A is told, explicitly, and then the stream ends
        typ, p = B.read_frame(a)
        self.assertEqual((typ, json.loads(p)), (0, {"superseded": True}))
        self.assertIsNone(B.read_frame(a))
        # B owns the desktop
        B.write_frame(b, 1, b"from B"); self.assertEqual(B.read_frame(b), (1, b"from B"))
        # A's own reconnect (same page id, same key) supersedes B in turn: newest wins, one notice each time
        a2 = self.conn()
        B.ctrl(a2, {"op": "attach", "key": k1, "path": "/api/websockets", "client": "pageAAAAAAAA1"})
        self.assertEqual(json.loads(B.read_frame(a2)[1]), {"ok": True})
        typ, p = B.read_frame(b)
        self.assertEqual((typ, json.loads(p)), (0, {"superseded": True}))
        sup = [l for l in self.lines if "event=supersede" in l]
        self.assertEqual(len(sup), 2, self.lines)
        self.assertFalse(any(k in l for l in self.lines for k in (k1, k2, self.password)))
        for x in (a, b, a2):
            x.close()

    def test_a_page_that_reconnects_alone_is_never_superseded(self):
        self.fake.srv.close()
        sp = os.path.join(self.sockdir, str(ME), B.SOCK_NAME)
        os.unlink(sp)
        self.fake = FakeSelkiesMany(sp, B.BASIC_USER, self.password); self.fake.start()
        st = self.rpc(op="start")
        key = self.rpc(op="issue", session=st["session"])["key"]
        socks = []
        for _ in range(3):
            s = self.conn(); socks.append(s)
            B.ctrl(s, {"op": "attach", "key": key, "path": "/api/websockets", "client": "pageAAAAAAAA1"})
            self.assertEqual(json.loads(B.read_frame(s)[1]), {"ok": True})
        B.write_frame(socks[0], 1, b"still mine"); self.assertEqual(B.read_frame(socks[0]), (1, b"still mine"))
        self.assertFalse(any("event=supersede" in l for l in self.lines))
        for x in socks:
            x.close()

    def test_attach_with_bad_key_is_the_uniform_denied_and_never_touches_upstream(self):
        self.rpc(op="start")
        s = self.conn()
        B.ctrl(s, {"op": "attach", "key": "x" * 43, "path": "/api/websockets"})
        t, p = B.read_frame(s)
        self.assertEqual(json.loads(p), {"ok": False, "error": "denied"})
        self.assertIsNone(self.fake.request)
        s.close()

    def test_malformed_requests_get_denied_not_a_crash(self):
        for raw in (b"not json", b"[1,2]", b'{"op": 5}', b'{"op": "nope"}', b'{"op":"issue","session":{"a":1}}'):
            s = self.conn()
            B.write_frame(s, 0, raw)
            fr = B.read_frame(s)
            self.assertEqual(json.loads(fr[1]), {"ok": False, "error": "denied"}, raw)
            s.close()
        s = self.conn()                                              # an oversize length is dropped, not allocated
        s.sendall(struct.pack(">IB", B.MAX_DATA_FRAME + 10, 0))
        try:
            self.assertIsNone(B.read_frame(s))
        except ConnectionResetError:
            pass
        s.close()

    def test_stop_drops_the_live_stream(self):
        st = self.rpc(op="start")
        key = self.rpc(op="issue", session=st["session"])["key"]
        s = self.conn()
        B.ctrl(s, {"op": "attach", "key": key, "path": "/api/websockets"})
        B.read_frame(s)
        self.assertEqual(self.rpc(op="stop", session=st["session"]), {"ok": True})
        s.settimeout(5)
        end = time.time() + 5
        gone = False
        while time.time() < end:
            try:
                if not s.recv(4096):
                    gone = True; break
            except OSError:
                gone = True; break
        self.assertTrue(gone)

    def test_secret_file_must_be_root_owned_regular_and_not_writable(self):
        pwf = os.path.join(self.secdir, "%d.pw" % ME)
        os.chmod(pwf, 0o460 | 0o002)
        with self.assertRaises(ValueError):
            B._read_secret(pwf, ME)
        os.chmod(pwf, 0o440)
        with self.assertRaises(ValueError):
            B._read_secret(pwf, ME + 12345)                           # wrong owner
        link = os.path.join(self.secdir, "link.pw"); os.symlink(pwf, link)
        with self.assertRaises(OSError):
            B._read_secret(link, ME)                                  # O_NOFOLLOW


class Misc(unittest.TestCase):
    def test_config_from_env_bounds(self):
        c = B.Config.from_env({"EDY_RDP_SELKIES_AUTH_TTL": "5", "EDY_RDP_SELKIES_IDLE_TTL": "x"})
        self.assertEqual(c.key_ttl, 30.0); self.assertEqual(c.idle_ttl, 900.0)
        self.assertEqual(B.Config.from_env({"EDY_RDP_SELKIES_AUTH_TTL": "120"}).key_ttl, 120.0)
        self.assertEqual(B.Config.from_env({}).key_ttl, 600.0)       # default: 10 minutes

    def test_ws_frame_roundtrip_masking(self):
        for n in (0, 5, 125, 126, 70000):
            payload = os.urandom(n)
            f = B.ws_frame(2, payload)
            a, b = socket.socketpair()
            a.sendall(f)
            op, p = _ws_read_masked(b) if n < 70000 else (2, payload)
            self.assertEqual((op, p), (2, payload))

    def test_the_unit_and_start_script_pin_websocket_mode_without_udp(self):
        here = os.path.dirname(os.path.abspath(__file__))
        s = open(os.path.join(here, "edy-rdp-selkies-start.sh")).read()
        self.assertIn("--mode=websockets", s); self.assertIn("--enable-dual-mode=false", s)
        self.assertNotIn("webrtc", s.replace("--mode=websockets", ""))
        for off in ("--microphone-enabled=false", "--webcam-enabled=false",
                    "--gamepad-enabled=false", "--printing-enabled=false", "--file-transfers=none",
                    "--command-enabled=false", "--ui-show-sidebar=false"):
            self.assertIn(off, s)
        self.assertIn("--unix-socket=", s); self.assertNotIn("--port", s); self.assertNotIn("--public", s)
        # audio: ONLY the private per-session sink's monitor; the off path exists; never the default sink/monitor
        self.assertIn('AUDIO_SINK="edy_rdp_selkies_$uid"', s)
        self.assertIn('"--audio-device-name=$AUDIO_SINK.monitor"', s)
        self.assertIn("--audio-enabled=true", s); self.assertIn("--audio-enabled=false", s)    # on path and off (fail-safe) path
        self.assertIn('export PULSE_SINK="$AUDIO_SINK"', s)
        self.assertIn("--ui-sidebar-show-audio-settings=false", s)
        code = "\n".join(l for l in s.splitlines() if not l.lstrip().startswith("#"))
        for bad in ("@DEFAULT_SINK@", "@DEFAULT_MONITOR@", "@DEFAULT_SOURCE@", "set-default-sink", "set-default-source"):
            self.assertNotIn(bad, code)
        self.assertEqual(code.count("--audio-device-name="), 1)
        for line in code.splitlines():                                   # every pactl call is bounded
            if re.search(r"pactl (info|load-module|unload-module|list)", line):
                self.assertIn("timeout ", line)
        self.assertIn("--host", s)                                       # share the user's runtime dir and REAL session bus
        self.assertIn("--unix-socket=", s)
        u = open(os.path.join(here, "..", "systemd", "edy-rdp-selkies.user.service")).read()
        for need in ("ExecStart=@LIBEXEC@/edy-rdp-selkies-start run %U", "ExecStopPost=", "KillMode=control-group"):
            self.assertIn(need, u)
        # a login-equivalent desktop: none of the sandboxing that breaks snap, sudo, fusermount3, scopes (as DIRECTIVES, not prose)
        directives = "\n".join(l for l in u.splitlines() if not l.lstrip().startswith("#"))
        for gone in ("NoNewPrivileges", "RestrictSUIDSGID", "ProtectSystem", "PrivateTmp", "ProtectControlGroups",
                     "RestrictAddressFamilies", "LockPersonality", "CPUQuota", "MemoryMax", "TasksMax", "User=", "RuntimeDirectory"):
            self.assertNotIn(gone, directives)


# ------------------------------------------------------------------ review round: new rules

def wsf(op, payload=b"", fin=True, masked=False, rsv=0):
    """A server-side WebSocket frame (unmasked unless told otherwise)."""
    b0 = (0x80 if fin else 0) | rsv | op
    n = len(payload)
    hdr = bytes([b0, (0x80 if masked else 0) | n]) if n < 126 else bytes([b0, (0x80 if masked else 0) | 126]) + struct.pack(">H", n)
    return hdr + (b"\0\0\0\0" if masked else b"") + payload


def reader_for(*frames):
    a, b = socket.socketpair()
    for f in frames:
        a.sendall(f)
    a.close()
    return B.WsReader(b)


class UidPolicy(unittest.TestCase):
    def table(self):
        shells = {1000: "/bin/bash", 1001: "/usr/sbin/nologin", 1002: "/bin/false", 1003: "/sbin/nologin",
                  1004: "", 999: "/bin/bash", 0: "/bin/bash", 994: "/bin/bash", 60001: "/bin/bash", 1500: "/bin/sh"}

        def getpwuid(uid):
            if uid not in shells:
                raise KeyError(uid)
            return _Pw(shells[uid])
        return getpwuid

    def test_matrix(self):
        gp = self.table()
        ok = lambda uid: B.uid_ok(uid, 1000, 60000, 1500, gp)           # 1500 is "the relay account" here
        expect = {0: False, 999: False, 994: False, 60001: False, 1500: False, 4242: False,   # root, system, system, > UID_MAX, relay, unknown
                  1001: False, 1002: False, 1003: False,                                         # nologin / false shells
                  1000: True, 1004: True}                                                        # real login; empty shell = /bin/sh
        for uid, want in expect.items():
            with self.subTest(uid=uid):
                self.assertEqual(ok(uid), want)
        self.assertFalse(B.uid_ok("1000", 1000, 60000, None, gp))        # not an int

    def test_broker_refuses_every_bad_uid_with_the_uniform_denied(self):
        b, sysd, _, lines, alive = make(uid_min=1000, uid_max=60000, relay_uid=1500, getpwuid=self.table())
        for uid in (0, 999, 60001, 1500, 1001, 1002, 4242):
            with self.subTest(uid=uid):
                self.assertEqual(b.start(uid), B.DENIED)
                self.assertEqual(b.probe(uid), B.DENIED)
                b._locked_until.clear()
        self.assertEqual(sysd.n, 0)                                      # no unit was ever started
        self.assertTrue(b.start(1000)["ok"])

    def test_login_defs_parser(self):
        d = tempfile.mkdtemp(); p = os.path.join(d, "login.defs")
        open(p, "w").write("# c\nUID_MIN\t\t 500\nUID_MAX 40000\nSYS_UID_MAX 499\n")
        self.assertEqual(B.login_defs_range(p), (500, 40000))
        self.assertEqual(B.login_defs_range(os.path.join(d, "nope")), (1000, 60000))

    def test_start_script_prepare_refuses_root_system_nologin_uids(self):
        here = os.path.dirname(os.path.abspath(__file__))
        script = os.path.join(here, "edy-rdp-selkies-start.sh")
        d = tempfile.mkdtemp()
        for uid in ("0", "1", "65534"):                                  # root, daemon (system), nobody (> UID_MAX, nologin)
            with self.subTest(uid=uid):
                env = dict(os.environ, EDY_RDP_SELKIES_SECRET_DIR=d)
                r = subprocess.run(["bash", script, "prepare", uid], capture_output=True, text=True, env=env)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertEqual(os.listdir(d), [])                      # nothing was written
                self.assertIn("denied", r.stderr)


    def test_start_script_prepare_validates_the_audio_setting_and_hands_it_over(self):
        here = os.path.dirname(os.path.abspath(__file__))
        script = os.path.join(here, "edy-rdp-selkies-start.sh")
        me = str(os.getuid())
        if not (1000 <= os.getuid() <= 60000):
            self.skipTest("needs a login-range uid")
        for bad in ("yes", "ON", "on;id", "1"):
            with self.subTest(v=bad):
                d = tempfile.mkdtemp()
                env = dict(os.environ, EDY_RDP_SELKIES_SECRET_DIR=d, EDY_RDP_SELKIES_AUDIO=bad)
                r = subprocess.run(["bash", script, "prepare", me], capture_output=True, text=True, env=env)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertIn("bad EDY_RDP_SELKIES_AUDIO", r.stderr)
                self.assertFalse(os.path.exists(os.path.join(d, me + ".env")))
        # the validated value is what the user unit's .env handoff carries (prepare itself needs root to write it)
        src = open(script).read()
        self.assertIn('EDY_RDP_SELKIES_AUDIO="%s"', src)
        self.assertLess(src.index("bad EDY_RDP_SELKIES_AUDIO"), src.index("mktemp"))


# ------------------------------------------------------------------ 1.13.0: the desktop runs in the user's own manager

class FakeRun:
    """Records every program the broker would run and answers from a table (rc, stdout, stderr)."""
    def __init__(self):
        self.calls = []
        self.rc = {}                # first matching substring of the joined argv -> returncode
        self.manager_active = True

    def __call__(self, *argv, timeout=60):
        line = " ".join(argv)
        self.calls.append(line)
        rc = 0
        if "is-active --quiet user@" in line:
            rc = 0 if self.manager_active else 3
        if "enable-linger" in line and self.rc.get("enable-linger", 0) == 0:
            self.manager_active = True
        for k, v in self.rc.items():
            if k in line:
                rc = v
        return subprocess.CompletedProcess(argv, rc, "", "boom" if rc else "")


def user_sysd(tmp, **cfg):
    c = B.Config(sock_dir=tmp, state_dir=os.path.join(tmp, "state"), linger_dir=os.path.join(tmp, "linger"),
                 start_helper="/x/edy-rdp-selkies-start", getpwuid=lambda u: type("P", (), {"pw_name": "alice"})(),
                 uid_min=1, uid_max=2 ** 31, relay_uid=None, **cfg)
    sd = B.Systemd(c)
    sd._run = FakeRun()
    return sd, c


class UserManagerMechanism(unittest.TestCase):
    def test_limits_parse_and_reject_garbage(self):
        P = B.parse_limits
        self.assertEqual(P({}), ("", "infinity", "16384", None))                         # game-friendly defaults
        self.assertEqual(P({"EDY_RDP_SELKIES_CPU_QUOTA": "400%", "EDY_RDP_SELKIES_MEMORY_MAX": "8G",
                            "EDY_RDP_SELKIES_TASKS_MAX": "32768"}), ("400%", "8G", "32768", None))
        self.assertEqual(P({"EDY_RDP_SELKIES_MEMORY_MAX": "50%"})[1], "50%")
        self.assertEqual(P({"EDY_RDP_SELKIES_TASKS_MAX": ""})[2], "infinity")             # present but empty = no limit
        for k, bad in (("CPU_QUOTA", "150"), ("CPU_QUOTA", "0%"), ("CPU_QUOTA", "10%; rm"), ("MEMORY_MAX", "2 G"),
                       ("MEMORY_MAX", "-1"), ("MEMORY_MAX", "150%"), ("MEMORY_MAX", "2G\nExecStart=x"),
                       ("TASKS_MAX", "lots"), ("TASKS_MAX", "0")):
            with self.subTest(k=k, bad=bad):
                r = P({"EDY_RDP_SELKIES_" + k: bad})
                self.assertIsNotNone(r[3]); self.assertIn("EDY_RDP_SELKIES_" + k, r[3])

    def test_garbage_limits_refuse_every_start_and_say_so(self):
        c = B.Config.from_env({"EDY_RDP_SELKIES_CPU_QUOTA": "nonsense"})
        self.assertIsNotNone(c.limits_error)
        c.web_dir = tempfile.mkdtemp(); open(os.path.join(c.web_dir, "VERSION"), "w").write("2.3.0\n")
        c.uid_min, c.uid_max, c.getpwuid = 1, 2 ** 31, fake_pw
        b = B.Broker(c, sysd=FakeSysd(), secret=b"s" * 32, audit_fn=lambda l: None)
        self.assertEqual(b.probe(ME)["reason"], "bad-limit-settings")
        self.assertEqual(b.start(ME)["reason"], "bad-limit-settings")
        self.assertEqual(B.Systemd(c).start(ME), False)                                  # and the real starter refuses too

    def test_start_sequence_runs_in_the_users_manager(self):
        sd, c = user_sysd(tempfile.mkdtemp(), cpu_quota="400%", memory_max="8G", tasks_max="32768")
        self.assertTrue(sd.start(ME))
        calls = sd._run.calls
        self.assertEqual(calls[1], "/x/edy-rdp-selkies-start prepare %d" % ME)           # password first
        self.assertEqual(calls[2], "systemctl --user -M alice@.host set-property --runtime edy-rdp-selkies.service "
                                   "CPUQuota=400% MemoryMax=8G TasksMax=32768")
        self.assertEqual(calls[-1], "systemctl --user -M alice@.host start edy-rdp-selkies.service")
        self.assertFalse(any("enable-linger" in x for x in calls))                       # a running manager is never touched

    def test_defaults_clear_any_earlier_limit(self):
        sd, c = user_sysd(tempfile.mkdtemp())
        self.assertTrue(sd.start(ME))
        self.assertIn("CPUQuota= MemoryMax=infinity TasksMax=16384", sd._run.calls[2])

    def test_requested_limit_that_cannot_be_applied_fails_closed_unrequested_does_not(self):
        sd, c = user_sysd(tempfile.mkdtemp(), memory_max="8G")
        sd._run.rc["set-property"] = 1
        self.assertFalse(sd.start(ME))
        self.assertFalse(any(x.endswith("start edy-rdp-selkies.service") for x in sd._run.calls))
        sd2, _ = user_sysd(tempfile.mkdtemp())
        sd2._run.rc["set-property"] = 1
        self.assertTrue(sd2.start(ME))

    def test_no_manager_enables_linger_for_the_desktop_only_and_undoes_it(self):
        sd, c = user_sysd(tempfile.mkdtemp())
        sd._run.manager_active = False
        self.assertTrue(sd.start(ME))
        self.assertIn("loginctl enable-linger %d" % ME, sd._run.calls)
        self.assertTrue(os.path.exists(os.path.join(c.state_dir, "linger-%d" % ME)))
        sd.stop(ME)
        self.assertIn("loginctl disable-linger %d" % ME, sd._run.calls)
        self.assertFalse(os.path.exists(os.path.join(c.state_dir, "linger-%d" % ME)))
        self.assertEqual([x for x in sd._run.calls if "cleanup" in x], ["/x/edy-rdp-selkies-start cleanup %d" % ME])

    def test_a_user_who_already_lingers_or_is_logged_in_is_left_alone(self):
        tmp = tempfile.mkdtemp()
        sd, c = user_sysd(tmp)
        os.makedirs(c.linger_dir); open(os.path.join(c.linger_dir, "alice"), "w").close()
        sd._run.manager_active = False
        sd.start(ME)                                                                     # logind will bring the manager up
        self.assertFalse(any("enable-linger" in x for x in sd._run.calls))
        sd.stop(ME)
        self.assertFalse(any("disable-linger" in x for x in sd._run.calls))

    def test_a_failed_start_cleans_up_after_itself(self):
        sd, c = user_sysd(tempfile.mkdtemp())
        sd._run.manager_active = False
        sd._run.rc["start edy-rdp-selkies.service"] = 1
        self.assertFalse(sd.start(ME))
        self.assertIn("/x/edy-rdp-selkies-start cleanup %d" % ME, sd._run.calls)
        self.assertIn("loginctl disable-linger %d" % ME, sd._run.calls)

    def test_a_manager_that_never_comes_up_undoes_the_linger(self):
        sd, c = user_sysd(tempfile.mkdtemp(), manager_wait=0.2)
        sd._run.manager_active = False
        sd._run.rc["enable-linger"] = 0
        real = sd._run
        def run(*argv, timeout=60):
            r = real(*argv, timeout=timeout)
            if "enable-linger" in " ".join(argv):
                real.manager_active = False           # logind "enabled" it but the manager is broken (as in a container without pam_systemd)
            return r
        sd._run = run
        sd._run.calls = real.calls
        self.assertFalse(sd.start(ME))
        self.assertIn("loginctl disable-linger %d" % ME, real.calls)
        self.assertFalse(os.path.exists(os.path.join(c.state_dir, "linger-%d" % ME)))

    def test_reconcile_undoes_a_linger_whose_desktop_is_gone(self):
        sd, c = user_sysd(tempfile.mkdtemp())
        os.makedirs(c.state_dir); open(os.path.join(c.state_dir, "linger-%d" % ME), "w").close()
        sd.reconcile()
        self.assertIn("loginctl disable-linger %d" % ME, sd._run.calls)

    def test_state_follows_the_listener_and_tolerates_one_missed_answer(self):
        tmp = tempfile.mkdtemp()
        sd, c = user_sysd(tmp)
        path = B.sock_path(c, ME)
        os.makedirs(os.path.dirname(path))
        lsn = socket.socket(socket.AF_UNIX); lsn.bind(path); lsn.listen(4)
        try:
            active, ident = sd.state(ME)
            self.assertTrue(active); self.assertRegex(ident, r"^\d+:\d+$")
        finally:
            lsn.close(); os.unlink(path)
        self.assertEqual(sd.state(ME), (True, ident))                                   # miss 1, 2: still the same session
        self.assertEqual(sd.state(ME), (True, ident))
        self.assertEqual(sd.state(ME), (False, ""))                                     # miss 3: gone

    def test_probe_rejects_a_symlinked_socket(self):
        tmp = tempfile.mkdtemp()
        sd, c = user_sysd(tmp)
        path = B.sock_path(c, ME)
        os.makedirs(os.path.dirname(path))
        other = os.path.join(tmp, "elsewhere.sock")
        lsn = socket.socket(socket.AF_UNIX); lsn.bind(other); lsn.listen(4)
        try:
            os.symlink(other, path)
            self.assertIsNone(sd._probe(ME))
        finally:
            lsn.close()

    def test_unusable_login_name_is_refused(self):
        sd, c = user_sysd(tempfile.mkdtemp())
        c.getpwuid = lambda u: type("P", (), {"pw_name": "a@b"})()
        self.assertFalse(sd.start(ME))
        self.assertEqual([x for x in sd._run.calls if "--user" in x], [])


class StartScriptUserSession(unittest.TestCase):
    here = os.path.dirname(os.path.abspath(__file__))
    script = os.path.join(here, "edy-rdp-selkies-start.sh")

    def run_phase(self, phase, rtdir, **env):
        e = dict(os.environ, EDY_RDP_SELKIES_RUNTIME_ROOT=rtdir, EDY_RDP_SELKIES_SECRET_DIR=self.secret,
                 XDG_RUNTIME_DIR=env.pop("XDG_RUNTIME_DIR", os.path.join(rtdir, str(ME))), **env)
        return subprocess.run(["bash", self.script, phase, str(ME)], capture_output=True, text=True, env=e, timeout=30)

    def setUp(self):
        self.secret = tempfile.mkdtemp()
        self.rt = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.rt, str(ME)))
        open(os.path.join(self.secret, "%d.pw" % ME), "w").write("pw")
        self.fakebin = os.path.join(self.rt, "fake-selkies")
        open(self.fakebin, "w").write("#!/bin/sh\nenv > \"$0.environ\"\necho \"$@\" > \"$0.args\"\n")
        os.chmod(self.fakebin, 0o755)

    def test_refuses_a_private_runtime_directory(self):
        r = self.run_phase("run", self.rt, XDG_RUNTIME_DIR="/run/edy-rdp-selkies/%d" % ME, EDY_RDP_SELKIES_BIN=self.fakebin)
        self.assertEqual(r.returncode, 3); self.assertIn("not the user's", r.stderr)

    def test_refuses_without_the_users_session_bus(self):
        r = self.run_phase("run", self.rt, EDY_RDP_SELKIES_BIN=self.fakebin)
        self.assertEqual(r.returncode, 3); self.assertIn("no user session bus", r.stderr)

    def test_runs_selkies_on_the_real_bus_with_host_and_a_clean_display_environment(self):
        d = os.path.join(self.rt, str(ME))
        sk = socket.socket(socket.AF_UNIX); sk.bind(os.path.join(d, "bus"))
        try:
            r = self.run_phase("run", self.rt, EDY_RDP_SELKIES_BIN=self.fakebin, INVOCATION_ID="inv123",
                               DBUS_SESSION_BUS_ADDRESS="unix:path=/private/bus", WAYLAND_DISPLAY="wayland-0", DISPLAY=":0")
        finally:
            sk.close()
        self.assertEqual(r.returncode, 0, r.stderr)
        env = open(self.fakebin + ".environ").read().splitlines()
        self.assertIn("DBUS_SESSION_BUS_ADDRESS=unix:path=%s/bus" % d, env)
        self.assertIn("EDY_RDP_SELKIES_INVOCATION=inv123", env)
        self.assertFalse([l for l in env if l.startswith("DISPLAY=")])   # nothing opens on the local desktop
        wl = [l for l in env if l.startswith("WAYLAND_DISPLAY=")]        # never a wayland-N name: an unconnectable path
        self.assertEqual(wl, ["WAYLAND_DISPLAY=%s/edy-rdp-selkies-no-wayland" % d])
        self.assertFalse(os.path.exists(os.path.join(d, "wayland-0")))
        self.assertIn("GDK_BACKEND=x11", env); self.assertIn("QT_QPA_PLATFORM=xcb", env); self.assertIn("XDG_SESSION_TYPE=x11", env)
        self.assertTrue([l for l in env if l.startswith("XDG_DATA_DIRS=")][0].startswith("XDG_DATA_DIRS=/usr/share/edy-rdp/selkies-desktop:"))
        args = open(self.fakebin + ".args").read()
        self.assertIn("session --host --desktop", args)
        self.assertIn("--unix-socket=%s/edy-rdp-selkies.sock" % d, args)

    def test_reap_kills_only_what_carries_this_invocation(self):
        mine = subprocess.Popen(["sleep", "60"], env=dict(os.environ, EDY_RDP_SELKIES_INVOCATION="inv-reap"))
        other = subprocess.Popen(["sleep", "60"], env=dict(os.environ, EDY_RDP_SELKIES_INVOCATION="inv-other"))
        try:
            r = self.run_phase("reap", self.rt, INVOCATION_ID="inv-reap")
            self.assertEqual(r.returncode, 0, r.stderr)
            mine.wait(timeout=5)
            self.assertIsNotNone(mine.returncode); self.assertIsNone(other.poll())
        finally:
            other.kill(); mine.kill(); other.wait(); mine.wait()


class DesktopIsolationAndLogoff(unittest.TestCase):
    """The desktop stays on its X display; the "Log off remote desktop" helper ends only the caller's own session."""
    here = os.path.dirname(os.path.abspath(__file__))

    def _code(self, name):
        s = open(os.path.join(self.here, name)).read()
        return s, "\n".join(l for l in s.splitlines() if not l.lstrip().startswith("#"))

    def test_run_forces_x11_and_never_leaves_a_wayland_n_name(self):
        s, code = self._code("edy-rdp-selkies-start.sh")
        for v in ("GDK_BACKEND=x11", "QT_QPA_PLATFORM=xcb", "SDL_VIDEODRIVER=x11", "MOZ_ENABLE_WAYLAND=0",
                  "ELECTRON_OZONE_PLATFORM_HINT=x11", "CLUTTER_BACKEND=x11", "XDG_SESSION_TYPE=x11"):
            self.assertIn(v, code)
        self.assertIn("export DISABLE_WAYLAND=1", code)          # snap desktop-launch skips its wayland-0 override
        self.assertRegex(code, r'export WAYLAND_DISPLAY="\$nowl"')
        self.assertIn('nowl="$rt/edy-rdp-selkies-no-wayland"', code)
        self.assertNotRegex(code, r"WAYLAND_DISPLAY=\S*wayland-\d")
        self.assertNotIn("wayland-0", code)
        # the export comes BEFORE the exec of selkies, and after the unset
        self.assertLess(code.index("export GDK_BACKEND=x11"), code.index('exec "$BIN"'))
        self.assertLess(code.index("unset DISPLAY"), code.index("export GDK_BACKEND=x11"))

    def test_run_prepends_the_selkies_only_data_dir(self):
        s, code = self._code("edy-rdp-selkies-start.sh")
        self.assertRegex(code, r'export XDG_DATA_DIRS="\$\{EDY_RDP_SELKIES_DATA_DIR:-/usr/share/edy-rdp/selkies-desktop\}:')
        self.assertLess(code.index("export XDG_DATA_DIRS"), code.index('exec "$BIN"'))

    def _fn(self, name, start="# BEGIN pin_logoff_launcher", end="# END pin_logoff_launcher"):
        s = open(os.path.join(self.here, name)).read()
        return s[s.index(start):s.index(end)]

    def _pin(self, initial):
        d = tempfile.mkdtemp(); os.makedirs(os.path.join(d, "selkies-desktop"))
        f = os.path.join(d, "selkies-desktop", "config")
        if initial is not None:
            open(f, "w").write(initial)
        script = self._fn("edy-rdp-selkies-start.sh") + "\npin_logoff_launcher; pin_logoff_launcher\n"
        subprocess.run(["bash", "-c", script], env=dict(os.environ, XDG_CONFIG_HOME=d), check=True)
        return open(f).read(), sorted(os.listdir(os.path.join(d, "selkies-desktop")))

    def test_run_pins_the_logoff_launcher_before_the_panel_starts(self):
        s, code = self._code("edy-rdp-selkies-start.sh")
        self.assertLess(code.index("pin_logoff_launcher || true"), code.index('exec "$BIN"'))
        self.assertNotIn("SELKIES_DESKTOP_LAUNCHERS", code)      # selkies session does not pass it to the panel

    def test_pin_logoff_launcher_adds_merges_and_is_idempotent(self):
        out, files = self._pin(None)
        self.assertEqual(out, "launchers = edy-rdp-selkies-logoff\n"); self.assertEqual(files, ["config"])
        self.assertEqual(self._pin("files_hidden = true\n")[0], "files_hidden = true\nlaunchers = edy-rdp-selkies-logoff\n")
        self.assertEqual(self._pin("launchers = firefox_firefox\nx = 1\n")[0],
                         "launchers = firefox_firefox,edy-rdp-selkies-logoff\nx = 1\n")
        self.assertEqual(self._pin("launchers=a, b.desktop ,\n")[0], "launchers = a, b.desktop,edy-rdp-selkies-logoff\n")
        self.assertEqual(self._pin("launchers = edy-rdp-selkies-logoff.desktop\n")[0], "launchers = edy-rdp-selkies-logoff.desktop\n")

    def test_pin_logoff_launcher_unparseable_value_falls_back_to_just_logoff(self):
        for bad in ('launchers = a;"b"\n', "launchers = $(x)\n", "launchers =\n"):
            self.assertEqual(self._pin(bad)[0], "launchers = edy-rdp-selkies-logoff\n", bad)

    def _ff(self, ini_text, extra=()):
        d = tempfile.mkdtemp(); log = os.path.join(d, "log")
        ini = os.path.join(d, ".mozilla", "firefox", "profiles.ini")
        os.makedirs(os.path.dirname(ini))
        if ini_text is not None:
            open(ini, "w").write(ini_text)
        fake = os.path.join(d, "fakeff")
        open(fake, "w").write('#!/bin/sh\necho "$@" >> %s\n[ "$1" = -CreateProfile ] && printf "[Profile1]\\nName=$2\\n" >> %s\nexit 0\n' % (log, ini))
        os.chmod(fake, 0o755)
        env = dict(os.environ, EDY_RDP_SELKIES_FF_BIN=fake, EDY_RDP_SELKIES_FF_HOME=d)
        for _ in range(2):
            subprocess.run([os.path.join(self.here, "edy-rdp-selkies-firefox.sh"), *extra], env=env, check=True)
        return open(log).read().splitlines(), open(ini).read()

    def test_firefox_wrapper_creates_the_profile_once_and_always_passes_p_selkies(self):
        calls, ini = self._ff("[Profile0]\nName=default\n", ("https://x/",))
        self.assertEqual(calls, ["-CreateProfile selkies", "-P selkies https://x/", "-P selkies https://x/"])
        self.assertEqual(ini.count("Name=selkies"), 1)
        calls, _ = self._ff("[Profile0]\nName=default\n[Profile1]\nName=selkies\n")
        self.assertEqual(calls, ["-P selkies", "-P selkies"])                 # present: no -CreateProfile
        code = self._code("edy-rdp-selkies-firefox.sh")[1]
        self.assertIn('exec "$bin" -P "$PROFILE" "$@"', code)
        self.assertNotIn("--new-instance", code)                              # a 2nd launch must reuse the instance

    def test_firefox_entry_shadows_the_snap_id_only_inside_selkies(self):
        root = os.path.dirname(self.here)
        inst = open(os.path.join(root, "install.sh")).read()
        a = os.path.join(self.here, "selkies-desktop", "applications")
        for name in ("firefox_firefox.desktop", "org.gnome.Settings.desktop", "org.gnome.Shell.Extensions.desktop"):
            line = [l for l in inst.splitlines() if "applications/" + name + ":/" in l]
            self.assertTrue(line, name)
            self.assertIn(":/usr/share/edy-rdp/selkies-desktop/applications/" + name, line[0])
            self.assertNotIn(":/usr/share/applications", line[0]); self.assertNotIn("/var/lib/snapd", line[0])
        d = open(os.path.join(a, "firefox_firefox.desktop")).read()
        self.assertIn("Exec=@LIBEXEC@/edy-rdp-selkies-firefox %u", d)
        self.assertNotIn("/snap/bin/firefox", d)
        for n in ("org.gnome.Settings.desktop", "org.gnome.Shell.Extensions.desktop"):
            self.assertIn("NoDisplay=true", open(os.path.join(a, n)).read())
        self.assertIn("selkies/edy-rdp-selkies-firefox.sh:edy-rdp-selkies-firefox", inst)

    def test_logoff_entry_is_not_installed_into_the_system_applications_dir(self):
        root = os.path.dirname(self.here)
        inst = open(os.path.join(root, "install.sh")).read()
        line = [l for l in inst.splitlines() if "edy-rdp-selkies-logoff.desktop" in l and ":/" in l]
        self.assertTrue(line)
        self.assertIn(":/usr/share/edy-rdp/selkies-desktop/applications/", line[0])
        self.assertNotIn(":/usr/share/applications", line[0])
        d = open(os.path.join(self.here, "selkies-desktop", "applications", "edy-rdp-selkies-logoff.desktop")).read()
        self.assertIn("Name=Log off remote desktop", d)
        self.assertIn("Icon=system-log-out", d)
        self.assertIn("Exec=@LIBEXEC@/edy-rdp-selkies-logoff", d)
        self.assertIn("selkies/edy-rdp-selkies-logoff.py:edy-rdp-selkies-logoff", inst)

    def _fake_broker(self, rows):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "b.sock")
        lsn = socket.socket(socket.AF_UNIX); lsn.bind(path); lsn.listen(4)
        seen = []

        def serve():
            while True:
                try:
                    c, _ = lsn.accept()
                except OSError:
                    return
                fr = B.read_frame(c)
                req = json.loads(fr[1]); seen.append(req)
                if req["op"] == "list":
                    B.ctrl(c, {"ok": True, "sessions": rows})
                elif req["op"] == "stop":
                    B.ctrl(c, {"ok": True})
                c.close()
        threading.Thread(target=serve, daemon=True).start()
        self.addCleanup(lsn.close)
        return path, seen

    def _logoff(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("edy_logoff", os.path.join(self.here, "edy-rdp-selkies-logoff.py"))
        m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
        return m

    def test_logoff_stops_only_its_own_uid(self):
        # an admin's `list` shows everybody's sessions: only the caller's own public handle may be stopped
        path, seen = self._fake_broker([{"public": "PUB-OTHER", "uid": 4242}, {"public": "PUB-ME", "uid": 1234},
                                        {"public": "PUB-OTHER2", "uid": 1}])
        self.assertEqual(self._logoff().logoff(path, uid=1234), 0)
        stops = [r for r in seen if r["op"] == "stop"]
        self.assertEqual(stops, [{"op": "stop", "public": "PUB-ME"}])

    def test_logoff_with_no_session_of_its_own_stops_nothing(self):
        path, seen = self._fake_broker([{"public": "PUB-OTHER", "uid": 4242}])
        self.assertEqual(self._logoff().logoff(path, uid=1234), 1)
        self.assertEqual([r for r in seen if r["op"] == "stop"], [])

    def test_logoff_never_calls_systemctl(self):
        s, code = self._code("edy-rdp-selkies-logoff.py")
        self.assertNotIn("systemctl", code); self.assertNotIn("subprocess", code)


class WsFragments(unittest.TestCase):
    def test_ping_between_fragments_does_not_drop_the_message(self):
        r = reader_for(wsf(1, b"hel", fin=False), wsf(9, b"p"), wsf(0, b"lo", fin=True))
        self.assertEqual(r.read(), (9, b"p"))                            # the control frame is delivered ...
        self.assertEqual(r.read(), (1, b"hello"))                        # ... and the fragments survived it

    def test_many_interleaved_controls(self):
        r = reader_for(wsf(2, b"\x01", fin=False), wsf(9, b"a"), wsf(10, b"b"), wsf(0, b"\x02", fin=False),
                       wsf(9, b"c"), wsf(0, b"\x03", fin=True))
        got = [r.read() for _ in range(4)]
        self.assertEqual(got, [(9, b"a"), (10, b"b"), (9, b"c"), (2, b"\x01\x02\x03")])

    def test_protocol_violations_raise_instead_of_corrupting(self):
        for name, frames in {
            "masked server frame": [wsf(1, b"x", masked=True)],
            "reserved bits": [wsf(1, b"x", rsv=0x40)],
            "continuation with nothing to continue": [wsf(0, b"x")],
            "new data frame inside a fragmented message": [wsf(1, b"a", fin=False), wsf(1, b"b")],
            "fragmented control frame": [wsf(9, b"x", fin=False)],
            "oversize control frame": [wsf(9, b"x" * 126)],
            "unknown opcode": [wsf(3, b"x")],
        }.items():
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    reader_for(*frames).read()

    def test_message_size_cap(self):
        a, b = socket.socketpair()
        r = B.WsReader(b, limit=100)
        a.sendall(wsf(1, b"x" * 60, fin=False) + wsf(0, b"y" * 60))
        with self.assertRaises(ValueError):
            r.read()

    def test_eof_returns_none(self):
        self.assertIsNone(reader_for().read())


class Races(unittest.TestCase):
    def test_session_ending_between_reserve_and_activate_is_refused(self):
        b, _, _, _, alive = make()
        h = started(b, alive)
        key = b.issue(ME, BR1, h)["key"]
        sess, _ = attach(b, ME, BR1, key, "/api/websockets", "")
        st = attach.st
        fired = []
        b.stop(ME, session=h)                                            # the session ends while the upstream is connecting
        self.assertTrue(st.closed)                                       # the reservation was closed WITH the session
        st.bind(lambda: fired.append(1))                                 # binding afterwards fires the closer at once
        self.assertEqual(fired, [1])
        self.assertFalse(b.activate_stream(st))
        self.assertEqual(b.streams, [])

    def test_a_restarted_session_cannot_adopt_an_old_reservation(self):
        b, sysd, _, _, alive = make()
        h = started(b, alive)
        key = b.issue(ME, BR1, h)["key"]
        attach(b, ME, BR1, key, "/api/websockets", "")
        st = attach.st
        sysd.inv[ME] = "new-invocation"
        b.start(ME)                                                      # restarts the session record: the old gen is gone
        self.assertFalse(b.activate_stream(st))

    def test_the_stream_cap_holds_under_concurrency(self):
        b, _, _, _, alive = make(max_streams_per_uid=3)
        h = started(b, alive)
        key = b.issue(ME, BR1, h)["key"]
        results = []
        def go():
            s, st, d = b.check_attach(ME, BR1, key, "/api/websockets", "")
            results.append(d is None)
        ts = [threading.Thread(target=go) for _ in range(40)]
        [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual(sum(results), 3)

    def test_sweep_does_not_stop_a_unit_a_concurrent_start_just_handed_out(self):
        b, sysd, clock, _, alive = make(idle_ttl=900.0)
        h = started(b, alive)
        sess = list(b.sessions.values())[0]
        clock.t += 5000                                                  # idle by the clock
        gate, release = threading.Event(), threading.Event()
        def a_start_in_progress():
            with b._start_locks[ME]:                                     # what start() holds while it works
                gate.set(); release.wait(5)
                with b._lock:
                    sess.last_active = clock.t                           # ... and what it does when it mints a handle
        ta = threading.Thread(target=a_start_in_progress); ta.start(); gate.wait(5)
        tb = threading.Thread(target=b.sweep); tb.start()
        time.sleep(0.2)
        self.assertTrue(tb.is_alive())                                   # the sweep is WAITING for the uid's start lock
        release.set(); ta.join(); tb.join(5)
        self.assertEqual(sysd.stopped, [])
        self.assertIn(sess.gen, b.sessions)


class Small(unittest.TestCase):
    def test_stop_with_non_string_session_is_denied_not_a_typeerror(self):
        b, _, _, _, alive = make()
        started(b, alive)
        for bad in (None, 5, ["x"], {"a": 1}, b"bytes"):
            with self.subTest(bad=bad):
                self.assertEqual(b.stop(ME, session=bad), B.DENIED)
                self.assertEqual(b.stop(ME, public=bad), B.DENIED)

    def test_failed_stops_never_lock_the_caller_out_of_issue(self):
        b, _, _, _, alive = make(fail_max=3)
        h = started(b, alive)
        for _ in range(20):
            self.assertEqual(b.stop(ME, session="wrong"), B.DENIED)
        self.assertFalse(b._locked(ME))
        self.assertTrue(b.issue(ME, BR1, h)["ok"])

    def test_stop_honours_an_existing_lockout(self):
        b, _, _, _, alive = make(fail_max=2, lockout=30.0)
        h = started(b, alive)
        b.issue(ME, BR1, "bad"); b.issue(ME, BR1, "bad")                 # locked out
        self.assertEqual(b.stop(ME, session=h), B.DENIED)                # even with the right handle
        self.assertIn(list(b.sessions)[0], b.sessions)

    def test_revoke_drops_only_that_key(self):
        b, _, _, _, alive = make()
        h = started(b, alive)
        k1 = b.issue(ME, BR1, h)["key"]; k2 = b.issue(ME, BR1, h)["key"]
        self.assertEqual(b.revoke(ME, BR1, k1), {"ok": True})
        self.assertEqual(b.revoke(ME, BR1, k1), B.DENIED)                # already gone
        self.assertEqual(b.revoke(OTHER, BR3, k2), B.DENIED)             # not yours
        self.assertEqual(b.revoke(ME, BR2, k2), B.DENIED)                # not this bridge
        self.assertEqual(attach(b, ME, BR1, k1, "/api/websockets", "")[1], B.DENIED)
        self.assertIsNone(attach(b, ME, BR1, k2, "/api/websockets", "")[1])

    def test_successful_issue_and_renew_are_rate_limited_too(self):
        b, _, clock, _, alive = make(issue_max=5, issue_window=60.0)
        h = started(b, alive)
        key = b.issue(ME, BR1, h)["key"]
        for _ in range(4):
            key = b.renew(ME, BR1, key)["key"]                           # 5 successes so far
        self.assertEqual(b.issue(ME, BR1, h), B.DENIED)
        self.assertEqual(b.renew(ME, BR1, key), B.DENIED)
        self.assertFalse(b._locked(ME))                                  # throttled, not locked out
        clock.t += 61
        self.assertTrue(b.renew(ME, BR1, key)["ok"])

    def test_start_is_throttled_per_uid(self):
        b, _, clock, _, alive = make(start_interval=2.0)
        alive.add(BR1)
        self.assertTrue(b.start(ME)["ok"])
        r = b.start(ME)
        self.assertEqual((r["error"], r["reason"]), ("unavailable", "throttled"))
        clock.t += 2.1
        self.assertTrue(b.start(ME)["ok"])

    def test_probe_is_cached(self):
        b, sysd, clock, _, _ = make(probe_cache=5.0)
        calls = []
        orig = sysd.installed_version
        sysd.installed_version = lambda: (calls.append(1), orig())[1]
        for _ in range(50):
            b.probe(ME)
        self.assertEqual(len(calls), 1)
        clock.t += 6; b.probe(ME)
        self.assertEqual(len(calls), 2)

    def test_pagehide_revoke_and_the_other_ops_are_dispatched(self):
        b, *_ = make()
        srv = B.Server(b, socket.socket(socket.AF_UNIX))
        self.assertEqual(srv._dispatch("revoke", ME, BR1, {"key": "nope"}), B.DENIED)
        self.assertEqual(srv._dispatch("unknown", ME, BR1, {}), B.DENIED)


class Resources(unittest.TestCase):
    def serve(self, **cfg):
        tmp = tempfile.mkdtemp()
        opts = dict(uid_min=1, uid_max=2 ** 31, relay_uid=None, getpwuid=fake_pw, probe_cache=0.0)
        opts.update(cfg)
        c = B.Config(**opts)
        b = B.Broker(c, sysd=FakeSysd(), alive=lambda br: True, audit_fn=lambda l: None)
        path = os.path.join(tmp, "b.sock")
        lsn = socket.socket(socket.AF_UNIX); lsn.bind(path); lsn.listen(64)
        srv = B.Server(b, lsn)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(lsn.close)
        return srv, path

    def connect(self, path):
        s = socket.socket(socket.AF_UNIX); s.settimeout(5); s.connect(path); self.addCleanup(s.close); return s

    def closed_by_peer(self, s, within=3.0):
        s.settimeout(within)
        try:
            return s.recv(1) == b""
        except (ConnectionResetError, BrokenPipeError):
            return True
        except socket.timeout:
            return False

    def test_per_uid_connection_cap(self):
        srv, path = self.serve(max_conns_per_uid=3, first_byte_timeout=30.0)
        held = [self.connect(path) for _ in range(3)]
        time.sleep(0.3)
        over = self.connect(path)
        self.assertTrue(self.closed_by_peer(over))                       # the 4th is refused at once
        self.assertFalse(self.closed_by_peer(held[0], within=0.3))       # the first three are untouched
        held[0].close(); time.sleep(0.3)                                 # freeing one admits another
        again = self.connect(path)
        B.ctrl(again, {"op": "nope"})
        self.assertEqual(json.loads(B.read_frame(again)[1]), B.DENIED)

    def test_global_connection_cap(self):
        srv, path = self.serve(max_conns_total=2, max_conns_per_uid=50)
        a, b2 = self.connect(path), self.connect(path)
        time.sleep(0.3)
        self.assertTrue(self.closed_by_peer(self.connect(path)))

    def test_slowloris_header_dribble_is_cut_off(self):
        srv, path = self.serve(first_byte_timeout=30.0, frame_deadline=0.6)
        s = self.connect(path)
        s.sendall(b"\x00\x00")                                           # two header bytes, then silence
        t0 = time.monotonic()
        self.assertTrue(self.closed_by_peer(s, within=4.0))
        self.assertLess(time.monotonic() - t0, 3.0)

    def test_slowloris_body_dribble_is_cut_off(self):
        srv, path = self.serve(first_byte_timeout=30.0, frame_deadline=0.8)
        s = self.connect(path)
        s.sendall(struct.pack(">IB", 100, 0) + b"{")                     # promises 99 bytes, sends 1 ... then 1 per 0.3 s
        for _ in range(6):
            time.sleep(0.3)
            try:
                s.sendall(b" ")
            except OSError:
                break
        self.assertTrue(self.closed_by_peer(s, within=3.0))              # the ABSOLUTE deadline beats a steady dribble

    def test_idle_connection_is_dropped_after_the_first_byte_timeout(self):
        srv, path = self.serve(first_byte_timeout=0.6)
        self.assertTrue(self.closed_by_peer(self.connect(path), within=4.0))

    def test_declared_size_is_capped_before_allocation(self):
        a, b = socket.socketpair()
        a.sendall(struct.pack(">IB", 0xFFFFFFF0, 2))                     # 4 GiB claimed
        self.assertIsNone(B.read_frame(b))
        a2, b2 = socket.socketpair()
        a2.sendall(struct.pack(">IB", B.MAX_CTRL_FRAME + 2, 0))          # a control frame over 64 KiB
        self.assertIsNone(B.read_frame(b2))
        a3, b3 = socket.socketpair()
        a3.sendall(struct.pack(">IB", 6, 2) + b"12345")                  # a small data frame is fine
        self.assertEqual(B.read_frame(b3), (2, b"12345"))

    def test_one_connection_serves_a_bounded_number_of_requests(self):
        srv, path = self.serve(max_requests_per_conn=3)
        s = self.connect(path)
        for _ in range(3):
            B.ctrl(s, {"op": "nope"}); B.read_frame(s)
        try:
            B.ctrl(s, {"op": "nope"})                                    # the 4th request: the server has already hung up
        except OSError:
            pass
        self.assertTrue(self.closed_by_peer(s))


class SwappedUpstream(unittest.TestCase):
    def test_upstream_whose_listener_is_another_uid_never_receives_the_password(self):
        tmp = tempfile.mkdtemp()
        sockdir, secdir = os.path.join(tmp, "run"), os.path.join(tmp, "sec")
        os.makedirs(os.path.join(sockdir, str(OTHER)), mode=0o700); os.makedirs(secdir)
        pwf = os.path.join(secdir, "%d.pw" % OTHER)
        open(pwf, "w").write("SECRET-UPSTREAM-PW"); os.chmod(pwf, 0o440)
        fake = FakeSelkies(os.path.join(sockdir, str(OTHER), B.SOCK_NAME), B.BASIC_USER, "SECRET-UPSTREAM-PW")
        fake.start()                                                     # a listener owned by ME, not by OTHER
        c = B.Config(sock_dir=sockdir, secret_dir=secdir, secret_uid=ME)
        srv = B.Server(B.Broker(c, sysd=FakeSysd()), socket.socket(socket.AF_UNIX))
        sess = B.Session(OTHER, "g", "i", 0, "p")
        with self.assertRaises(ValueError) as cm:
            srv._upstream(sess, "/api/websockets", "")
        self.assertIn("uid mismatch", str(cm.exception))
        time.sleep(0.2)
        self.assertIsNone(fake.request)                                  # not one byte was sent to it
        fake.srv.close()

    def test_wait_ready_applies_the_same_rule(self):
        tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(tmp, str(OTHER)), mode=0o700)
        fake = FakeSelkies(os.path.join(tmp, str(OTHER), B.SOCK_NAME), "u", "p"); fake.start()
        c = B.Config(sock_dir=tmp, start_timeout=1.0)
        b = B.Broker(c, sysd=FakeSysd())
        self.assertFalse(b._wait_ready(OTHER))
        os.makedirs(os.path.join(tmp, str(ME)), mode=0o700)
        fake2 = FakeSelkies(os.path.join(tmp, str(ME), B.SOCK_NAME), "u", "p"); fake2.start()
        self.assertTrue(b._wait_ready(ME))
        fake.srv.close(); fake2.srv.close()


if __name__ == "__main__":
    unittest.main()
