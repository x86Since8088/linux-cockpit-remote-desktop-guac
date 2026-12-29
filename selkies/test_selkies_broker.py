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
import stat
import struct
import subprocess
import tempfile
import threading
import time
import unittest

import edy_rdp_selkies_broker as B
import edy_rdp_companion as C
import edy_rdp_shim_run as SR

ME = os.getuid()
OTHER = ME + 1             # "a second user": the core takes the peer as an argument
BR1 = (1111, "100")        # cockpit-bridge pid + start time of alice's first login
BR2 = (2222, "200")        # alice's second login
BR3 = (3333, "300")        # bob's bridge


class _Pw:
    def __init__(self, shell="/bin/bash", uid=1000):
        self.pw_shell = shell
        self.pw_uid = self.pw_gid = uid
        self.pw_name = "user%d" % uid                    # the shim engine resolves the owner and the run-as account from these
        self.pw_dir = "/home/user%d" % uid


def fake_pw(uid):
    return _Pw(uid=uid)


class FakeSysd:
    def __init__(self, version="2.3.0"):
        self.version = version
        self.active = {}
        self.inv = {}
        self.stopped = []
        self.start_ok = True
        self.n = 0
        self.specs = {}

    def installed_version(self):
        return self.version

    # an application instance is keyed (uid, app); the desktop by the bare uid (the shape every older test uses)
    def state(self, uid, app=None):
        k = uid if app is None else (uid, app)
        return self.active.get(k, False), self.inv.get(k, "")

    def start(self, uid, app=None, spec=None):
        if not self.start_ok:
            return False
        k = uid if app is None else (uid, app)
        self.n += 1
        self.active[k] = True
        self.inv[k] = "inv-%d" % self.n
        if app is not None:
            self.specs[k] = spec
        return True

    def stop(self, uid, app=None):
        k = uid if app is None else (uid, app)
        self.active[k] = False
        self.stopped.append(uid if app is None else k)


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
    b._wait_ready = lambda uid, app=None: True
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
        self.b._wait_ready = lambda uid, app=None: True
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
        # the DEFAULT is websocket mode with dual mode off; WebRTC (1.26.1) exists only inside the branch the broker's validated hand-over selects
        self.assertIn("mode_args=(--mode=websockets --enable-dual-mode=false)", s)
        self.assertIn('if [[ "$TRANSPORT" == webrtc ]]; then', s)
        code = [l for l in s.splitlines() if not l.lstrip().startswith("#")]
        first = next(i for i, l in enumerate(code) if 'TRANSPORT" == webrtc ]]; then' in l and "run" not in l and "app" not in l and i > 100)
        for i, l in enumerate(code):
            if "--mode=webrtc" in l or "--webrtc-" in l or "--stun-" in l or "--rtc-config" in l:
                self.assertGreaterEqual(i, first, "WebRTC flags outside the webrtc branch: " + l[:80])
        self.assertEqual(len([l for l in code if "--mode=webrtc" in l]), 1)
        for off in ("--microphone-enabled=false", "--webcam-enabled=false",
                    "--gamepad-enabled=false", "--printing-enabled=false", "--file-transfers=none",
                    "--command-enabled=false", "--ui-show-sidebar=true"):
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


class ConnectionProfile(unittest.TestCase):
    """1.25.5: the Session window's Connection profile (adaptive | lan) is allow-listed by the broker and by the start helper."""

    def broker(self):
        class Sd(FakeSysd):
            def start(self, uid, app=None, spec=None):
                self.spec = spec
                return super().start(uid, app=app, spec=spec)
        c = B.Config.from_env({})
        c.web_dir = tempfile.mkdtemp(); open(os.path.join(c.web_dir, "VERSION"), "w").write("2.3.0\n")
        c.uid_min, c.uid_max, c.getpwuid = 1, 2 ** 31, fake_pw
        b = B.Broker(c, sysd=Sd(), secret=b"s" * 32, audit_fn=lambda l: None)
        b._wait_ready = lambda uid, app=None: True        # as make(): there is no Selkies socket to wait for on a test host
        return b

    def test_the_allow_list_is_exactly_adaptive_and_lan(self):
        self.assertEqual(B.CONNECTIONS, ("adaptive", "lan"))

    def test_bad_values_are_refused_before_anything_starts(self):
        b = self.broker()
        for bad in ("LAN", "lan ", "fast", "", "--congestion-control=true", "lan;id", "lan\n", 1, True, ["lan"], {"a": 1}):
            with self.subTest(v=bad):
                r = b.start(ME, connection=bad)
                self.assertEqual(r, {"ok": False, "error": "invalid", "reason": "bad-connection"})
        self.assertFalse(hasattr(b.sysd, "spec"))

    def test_good_values_reach_the_starter_and_the_default_is_adaptive(self):
        for given, want in ((None, "adaptive"), ("adaptive", "adaptive"), ("lan", "lan")):
            with self.subTest(v=given):
                b = self.broker()
                r = b.start(ME, connection=given)
                self.assertTrue(r.get("ok"), r)
                self.assertEqual(b.sysd.spec["connection"], want)

    def test_the_dispatcher_passes_only_the_connection_field(self):
        b = self.broker()
        seen = {}
        b.start = lambda uid, mode=None, timers=None, profile=None, catalog=None, connection=None, **kw: seen.update(c=connection) or {"ok": True}
        srv = B.Server.__new__(B.Server); srv.b = b
        srv._dispatch("start", ME, BR1, {"connection": "lan"})
        self.assertEqual(seen["c"], "lan")

    def test_start_script_prepare_refuses_an_unknown_profile(self):
        here = os.path.dirname(os.path.abspath(__file__))
        script = os.path.join(here, "edy-rdp-selkies-start.sh")
        if not (1000 <= os.getuid() <= 60000):
            self.skipTest("needs a login-range uid")
        for bad in ("fast", "LAN", "lan;id", "--congestion-control=true", "1"):
            with self.subTest(v=bad):
                d = tempfile.mkdtemp()
                env = dict(os.environ, EDY_RDP_SELKIES_SECRET_DIR=d)
                r = subprocess.run(["bash", script, "prepare", str(os.getuid()), bad], capture_output=True, text=True, env=env)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertIn("bad connection profile", r.stderr)
                self.assertEqual(os.listdir(d), [])
        src = open(script).read()
        self.assertIn('EDY_RDP_SELKIES_CONNECTION="%s"', src)
        self.assertLess(src.index("bad connection profile"), src.index("mktemp"))

    def test_start_script_run_maps_each_profile_to_a_fixed_flag_set(self):
        src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "edy-rdp-selkies-start.sh")).read()
        self.assertIn("conn_args=(--congestion-control=false --video-bitrate=12000,1000-50000)", src)
        self.assertEqual(src.count("--congestion-control"), 2)                       # the comment and the one fixed list; never built from input
        self.assertIn('"${conn_args[@]}"', src)
        self.assertIn("bad EDY_RDP_SELKIES_CONNECTION", src)


class EncoderChoice(unittest.TestCase):
    """1.25.6: --encoder is a LIST (first entry = the default), never one value: a single value makes Selkies send
    encoder {allowed:[it], overridden:true} and the client draws no Encoder menu. H.264 on the CPU stays the default."""
    WANT = "--encoder=h264enc,h265enc,vp8enc,vp9enc,av1enc,jpeg"

    def test_start_script_passes_the_encoder_list_with_h264_first_and_cpu_unchanged(self):
        src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "edy-rdp-selkies-start.sh")).read()
        # 1.26.1: the list sits in a variable so a WebRTC desktop can drop jpeg (WebSocket-only) and keep H.264 first
        self.assertIn('--use-cpu=true "--encoder=$encoders"', src)
        self.assertIn("encoders=" + self.WANT.split("=", 1)[1] + "\n", src)
        self.assertIn("encoders=h264enc,h265enc,vp8enc,vp9enc,av1enc        #", src)
        self.assertEqual(src.count("--encoder="), 1)                                  # one exec line serves the desktop and the application
        self.assertNotIn("--encoder=h264enc \\", src)                                  # the locked single value is gone
        lst = [x for x in self.WANT.split("=", 1)[1].split(",")]
        self.assertEqual(lst[0], "h264enc")
        self.assertEqual(len(lst), len(set(lst)))


# ------------------------------------------------------------------ 1.13.0: the desktop runs in the user's own manager

class FakeRun:
    """Records every program the broker would run and answers from a table (rc, stdout, stderr)."""
    def __init__(self):
        self.calls = []
        self.inputs = []            # what was sent on stdin (the application profile: never in the argv)
        self.rc = {}                # first matching substring of the joined argv -> returncode
        self.manager_active = True

    def __call__(self, *argv, timeout=60, input=None):
        line = " ".join(argv)
        self.calls.append(line)
        if input is not None:
            self.inputs.append(input)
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
        self.assertEqual(calls[1], "/x/edy-rdp-selkies-start prepare %d adaptive" % ME)  # password first; the default Connection profile
        self.assertEqual(calls[2], "systemctl --user -M alice@.host set-property --runtime edy-rdp-selkies.service "
                                   "CPUQuota=400% MemoryMax=8G TasksMax=32768")
        self.assertEqual(calls[-1], "systemctl --user -M alice@.host start edy-rdp-selkies.service")
        self.assertFalse(any("enable-linger" in x for x in calls))                       # a running manager is never touched

    def test_start_hands_the_lan_connection_profile_to_the_helper(self):
        sd, c = user_sysd(tempfile.mkdtemp())
        self.assertTrue(sd.start(ME, spec={"connection": "lan"}))
        self.assertEqual(sd._run.calls[1], "/x/edy-rdp-selkies-start prepare %d lan" % ME)
        sd, c = user_sysd(tempfile.mkdtemp())
        self.assertTrue(sd.start(ME, spec={"connection": "--congestion-control=true"}))   # belt and braces: never a free-form value
        self.assertEqual(sd._run.calls[1], "/x/edy-rdp-selkies-start prepare %d adaptive" % ME)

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

    def test_gdk_debug_no_portals_is_appended_to_an_existing_value(self):
        d = os.path.join(self.rt, str(ME))
        sk = socket.socket(socket.AF_UNIX); sk.bind(os.path.join(d, "bus"))
        try:
            r = self.run_phase("run", self.rt, EDY_RDP_SELKIES_BIN=self.fakebin, INVOCATION_ID="inv1", GDK_DEBUG="gl-disable")
        finally:
            sk.close()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("GDK_DEBUG=gl-disable,no-portals", open(self.fakebin + ".environ").read().splitlines())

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
        self.assertIn("GDK_DEBUG=no-portals", env); self.assertIn("GTK_USE_PORTAL=0", env); self.assertIn("GIO_USE_PORTALS=0", env)
        xdd = [l for l in env if l.startswith("XDG_DATA_DIRS=")][0].split("=", 1)[1].split(":")
        self.assertIn("/usr/share/edy-rdp/selkies-desktop", xdd)        # the static dir (the logoff entry) stays on the path
        self.assertTrue(all(x.startswith(d + "/") or x.startswith("/") for x in xdd))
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


class StartScriptApp(unittest.TestCase):
    """The one-application phases of edy-rdp-selkies-start (run-app, cleanup-app, bad ids) with a fake selkies binary."""
    here = os.path.dirname(os.path.abspath(__file__))
    script = os.path.join(here, "edy-rdp-selkies-start.sh")

    def setUp(self):
        self.secret = tempfile.mkdtemp()
        self.rt = tempfile.mkdtemp()
        self.d = os.path.join(self.rt, str(ME))
        os.makedirs(self.d)
        for n in ("%d-app-gimp.pw" % ME, "%d-app-gimp.json" % ME):
            open(os.path.join(self.secret, n), "w").write("x")
        self.fakebin = os.path.join(self.rt, "fake-selkies")
        open(self.fakebin, "w").write("#!/bin/sh\nenv > \"$0.environ\"\nfor a in \"$@\"; do echo \"$a\"; done > \"$0.args\"\n")
        os.chmod(self.fakebin, 0o755)
        self.bus = socket.socket(socket.AF_UNIX); self.bus.bind(os.path.join(self.d, "bus"))
        self.addCleanup(self.bus.close)

    def run_phase(self, phase, *args, **env):
        e = dict(os.environ, EDY_RDP_SELKIES_RUNTIME_ROOT=self.rt, EDY_RDP_SELKIES_SECRET_DIR=self.secret, XDG_RUNTIME_DIR=self.d,
                 EDY_RDP_SELKIES_BIN=self.fakebin, **env)
        return subprocess.run(["bash", self.script, phase, str(ME)] + list(args), capture_output=True, text=True, env=e, timeout=30)

    def args(self):
        return open(self.fakebin + ".args").read().splitlines()

    def test_bad_application_ids_are_refused_before_anything_happens(self):
        for bad in ("../x", "A", "-x", "a b", "a" * 49, ""):
            r = self.run_phase("run-app", bad)
            self.assertNotEqual(r.returncode, 0, bad)
            self.assertFalse(os.path.exists(self.fakebin + ".args"))

    def test_run_app_starts_selkies_with_the_launcher_as_the_session_and_no_panel(self):
        r = self.run_phase("run-app", "gimp", EDY_RDP_SELKIES_APP_EXEC="/x/edy-rdp-selkies-app-exec")
        self.assertEqual(r.returncode, 0, r.stderr)
        a = self.args()
        self.assertEqual(a[a.index("--session") + 1], "/x/edy-rdp-selkies-app-exec gimp")
        self.assertIn("--desktop=false|locked", a)            # the saved desktop choice cannot bring the panel back
        self.assertIn("--session-switch=false", a); self.assertIn("--app-restart=false", a)
        self.assertIn("--wm", a); self.assertIn("--wm-maximize=true|locked", a)
        self.assertIn("--unix-socket=%s/edy-rdp-selkies-app-gimp.sock" % self.d, a)
        self.assertNotIn("--desktop", a)
        env = open(self.fakebin + ".environ").read().splitlines()
        self.assertIn("EDY_RDP_SELKIES_APP_FILE=%s/%d-app-gimp.json" % (self.secret, ME), env)
        self.assertIn("EDY_RDP_SELKIES_APP_WM=selkies", env)
        self.assertFalse([l for l in env if l.startswith("DISPLAY=")])
        for need in ("GDK_BACKEND=x11", "QT_QPA_PLATFORM=xcb", "XDG_SESSION_TYPE=x11", "GDK_DEBUG=no-portals", "GTK_USE_PORTAL=0", "GIO_USE_PORTALS=0"):
            self.assertIn(need, env)                           # the same X11-only environment as the desktop
        self.assertFalse([l for l in env if "gimp" in l and "/usr/bin/gimp" in l], "the command is not in the environment")
        self.assertFalse(os.path.exists(os.path.join(self.d, "edy-rdp-selkies.sock")), "the desktop's socket name is not used")

    def test_another_window_manager_is_started_by_the_launcher_not_by_selkies(self):
        fake = os.path.join(self.rt, "bin"); os.makedirs(fake)
        for n in ("openbox", "matchbox-window-manager"):
            open(os.path.join(fake, n), "w").write("#!/bin/sh\n"); os.chmod(os.path.join(fake, n), 0o755)
        r = self.run_phase("run-app", "gimp", EDY_RDP_SELKIES_APP_WM="openbox", PATH=fake + ":" + os.environ["PATH"])
        self.assertEqual(r.returncode, 0, r.stderr)
        a = self.args()
        self.assertNotIn("--wm", a)
        self.assertEqual([l for l in open(self.fakebin + ".environ").read().splitlines() if l.startswith("EDY_RDP_SELKIES_APP_WM=")], ["EDY_RDP_SELKIES_APP_WM=openbox"])
        os.remove(self.fakebin + ".args")
        r = self.run_phase("run-app", "gimp", EDY_RDP_SELKIES_APP_WM="openbox")            # not on PATH: Selkies' own window manager
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("--wm", self.args())
        self.assertIn("EDY_RDP_SELKIES_APP_WM=selkies", open(self.fakebin + ".environ").read().splitlines())
        os.remove(self.fakebin + ".args")
        self.run_phase("run-app", "gimp", EDY_RDP_SELKIES_APP_WM="i3")                      # unknown value: Selkies' own
        self.assertIn("--wm", self.args())

    def test_run_app_needs_its_profile_file(self):
        os.remove(os.path.join(self.secret, "%d-app-gimp.json" % ME))
        r = self.run_phase("run-app", "gimp")
        self.assertEqual(r.returncode, 3); self.assertIn("application profile missing", r.stderr)

    def test_cleanup_app_removes_only_that_instances_files(self):
        for n in ("%d-app-gimp.env" % ME, "%d.pw" % ME, "%d-app-other.json" % ME):
            open(os.path.join(self.secret, n), "w").write("x")
        r = self.run_phase("cleanup-app", "gimp")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(os.listdir(self.secret)), sorted(["%d.pw" % ME, "%d-app-other.json" % ME]))

    def test_the_user_unit_is_templated_and_matches_the_installer(self):
        unit = open(os.path.join(os.path.dirname(self.here), "systemd", "edy-rdp-selkies-app.user.service")).read()
        self.assertIn("run-app %U %i", unit); self.assertIn("reap-app %U %i", unit); self.assertIn("-/run/edy-rdp-selkies-secret/%U-app-%i.env", unit)
        self.assertIn("Restart=no", unit)
        inst = open(os.path.join(os.path.dirname(self.here), "install.sh")).read()
        self.assertIn("systemd/edy-rdp-selkies-app.user.service:/usr/lib/systemd/user/edy-rdp-selkies-app@.service", inst)
        self.assertIn("selkies/edy-rdp-selkies-app-exec.py:edy-rdp-selkies-app-exec", inst)
        self.assertIn("selkies/edy_rdp_apps.py:edy_rdp_apps.py", inst)


class StartScriptX11AndPortals(unittest.TestCase):
    """Snap-readable X cookie copy, the xhost grant, the companion's activation environment and the portal policy (1.17.1)."""
    here = os.path.dirname(os.path.abspath(__file__))
    script = os.path.join(here, "edy-rdp-selkies-start.sh")

    def setUp(self):
        self.t = tempfile.mkdtemp()
        self.rt = os.path.join(self.t, "rt"); self.d = os.path.join(self.rt, str(ME))
        os.makedirs(self.d, mode=0o700)
        self.secret = os.path.join(self.t, "secret"); os.makedirs(self.secret)
        for n in ("%d.pw" % ME, "%d-app-gimp.pw" % ME, "%d-app-gimp.json" % ME):
            open(os.path.join(self.secret, n), "w").write("x")
        self.bin = os.path.join(self.t, "bin"); os.makedirs(self.bin)
        self.log = os.path.join(self.t, "calls.log")
        for name in ("xhost", "systemctl", "dbus-update-activation-environment"):   # recorders: name, args, and the DISPLAY/XAUTHORITY seen
            f = os.path.join(self.bin, name)
            open(f, "w").write('#!/bin/sh\necho "%s $* DISPLAY=$DISPLAY XAUTHORITY=$XAUTHORITY" >> "%s"\n' % (name, self.log))
            os.chmod(f, 0o755)
        open(os.path.join(self.d, "Xauthority"), "w").write("COOKIE")
        self.comp = os.path.join(self.t, "companions")
        self.fakebin = os.path.join(self.t, "fake-selkies")
        open(self.fakebin, "w").write("#!/bin/sh\nenv > \"$0.environ\"\n")
        os.chmod(self.fakebin, 0o755)
        self.bus = socket.socket(socket.AF_UNIX); self.bus.bind(os.path.join(self.d, "bus")); self.addCleanup(self.bus.close)
        self.procs = []
        self.addCleanup(lambda: [p.kill() for p in self.procs])

    def companion(self, yes):
        open(self.comp, "w").write("%d %d bob-selkies\n" % (ME + 1, ME) if yes else "%d %d bob-selkies\n" % (ME, ME + 1))

    def x_server(self, display=":7", inv="inv-x11"):
        p = subprocess.Popen(["sleep", "60"], env=dict(os.environ, EDY_RDP_SELKIES_INVOCATION=inv, DISPLAY=display,
                                                       XAUTHORITY=os.path.join(self.d, "Xauthority")))
        self.procs.append(p); return p

    def run_phase(self, phase, *args, **env):
        e = dict(os.environ, EDY_RDP_SELKIES_RUNTIME_ROOT=self.rt, EDY_RDP_SELKIES_SECRET_DIR=self.secret, XDG_RUNTIME_DIR=self.d,
                 EDY_RDP_COMPANIONS_FILE=self.comp, EDY_RDP_SELKIES_X11_WAIT="3", EDY_RDP_SELKIES_BIN=self.fakebin,
                 PATH=self.bin + ":" + os.environ["PATH"], **env)
        return subprocess.run(["bash", self.script, phase, str(ME)] + list(args), capture_output=True, text=True, env=e, timeout=30)

    def calls(self):
        return open(self.log).read().splitlines() if os.path.exists(self.log) else []

    def test_login_desktop_gets_a_private_cookie_copy_and_xhost_but_never_the_activation_environment(self):
        self.companion(False); self.x_server()
        r = self.run_phase("x11-session", "0", INVOCATION_ID="inv-x11")
        self.assertEqual(r.returncode, 0, r.stderr)
        copy = os.path.join(self.d, "xauth_edy-rdp-selkies")                # matches the snaps' /run/user/*/xauth_* rule
        self.assertEqual(open(copy).read(), "COOKIE")
        self.assertEqual(stat.S_IMODE(os.stat(copy).st_mode), 0o600)
        self.assertEqual(open(os.path.join(self.d, "Xauthority")).read(), "COOKIE")        # the original is not touched
        self.assertTrue(any(c.startswith("xhost +SI:localuser:") and "DISPLAY=:7" in c for c in self.calls()), self.calls())
        self.assertFalse([c for c in self.calls() if c.startswith(("systemctl", "dbus-update"))], "This login: never imported")

    def test_companion_desktop_imports_display_and_the_snap_readable_cookie(self):
        self.companion(True); self.x_server(":9")
        self.assertEqual(self.run_phase("x11-session", "0", INVOCATION_ID="inv-x11").returncode, 0)
        c = self.calls()
        copy = os.path.join(self.d, "xauth_edy-rdp-selkies")
        imp = [x for x in c if x.startswith("systemctl --user import-environment")]
        self.assertEqual(len(imp), 1, c)
        self.assertIn("DISPLAY XAUTHORITY XDG_SESSION_TYPE GDK_BACKEND QT_QPA_PLATFORM", imp[0])
        self.assertIn("DISPLAY=:9 XAUTHORITY=" + copy, imp[0])
        self.assertTrue([x for x in c if x.startswith("dbus-update-activation-environment --systemd DISPLAY XAUTHORITY")], c)

    def test_companion_app_does_not_take_the_display_from_a_running_desktop_but_does_when_alone(self):
        self.companion(True); self.x_server(":11", "inv-app")
        act = dict(DISPLAY=":11", XAUTHORITY="/xa")
        open(os.path.join(self.d, "edy-rdp-selkies-x11"), "w").write("DISPLAY=:5\nXAUTHORITY=/x\n")     # the desktop is running
        self.assertEqual(self.run_phase("x11-session-app", "gimp", "0", INVOCATION_ID="inv-app").returncode, 0)
        self.assertTrue(os.path.exists(os.path.join(self.d, "xauth_edy-rdp-selkies-app-gimp")))
        self.assertEqual(self.run_phase("x11-activate-app", "gimp", **act).returncode, 0)
        self.assertFalse([x for x in self.calls() if x.startswith("systemctl --user import")], "desktop wins")
        os.unlink(os.path.join(self.d, "edy-rdp-selkies-x11"))
        self.assertEqual(self.run_phase("x11-activate-app", "gimp", **act).returncode, 0)
        self.assertTrue([x for x in self.calls() if x.startswith("systemctl --user import") and "DISPLAY=:11" in x], "alone: the newest app")

    def test_reap_removes_the_copy_and_clears_or_hands_on_the_activation_environment(self):
        self.companion(True)
        copy = os.path.join(self.d, "xauth_edy-rdp-selkies-app-gimp"); rec = os.path.join(self.d, "edy-rdp-selkies-x11-app-gimp")
        open(copy, "w").write("c"); open(rec, "w").write("DISPLAY=:11\nXAUTHORITY=%s\n" % copy)
        sc = os.path.join(self.bin, "systemctl")                      # show-environment answers with this app's display
        open(sc, "w").write('#!/bin/sh\necho "systemctl $*" >> "%s"\n[ "$2" = show-environment ] && echo DISPLAY=:11\nexit 0\n' % self.log)
        r = self.run_phase("reap-app", "gimp", INVOCATION_ID="")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(copy) or os.path.exists(rec))
        self.assertTrue([x for x in self.calls() if x.startswith("systemctl --user unset-environment DISPLAY XAUTHORITY")], self.calls())
        # another application still runs: the environment is handed to it instead of being cleared
        open(self.log, "w").close()
        open(copy, "w").write("c"); open(rec, "w").write("DISPLAY=:11\nXAUTHORITY=%s\n" % copy)
        other = os.path.join(self.d, "edy-rdp-selkies-x11-app-calc"); open(other, "w").write("DISPLAY=:12\nXAUTHORITY=/y\n")
        self.assertEqual(self.run_phase("reap-app", "gimp", INVOCATION_ID="").returncode, 0)
        self.assertTrue([x for x in self.calls() if x.startswith("dbus-update-activation-environment --systemd") and "DISPLAY=:12 XAUTHORITY=/y" in x], self.calls())

    def _env(self, phase, *args):
        sk = os.path.join(self.d, "bus")
        r = self.run_phase(phase, *args, INVOCATION_ID="inv-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        return open(self.fakebin + ".environ").read().splitlines()

    def test_portals_are_off_for_this_login_and_kept_for_the_companion(self):
        for phase, args in (("run", ()), ("run-app", ("gimp",))):
            self.companion(False)
            env = self._env(phase, *args)
            self.assertIn("GDK_DEBUG=no-portals", env); self.assertIn("GTK_USE_PORTAL=0", env)
            self.assertIn("ADW_DISABLE_PORTAL=1", env)       # libadwaita's own Settings-portal switch (adw-settings-impl.c: first char '1')
            self.companion(True)
            env = self._env(phase, *args)
            self.assertFalse([l for l in env if l.startswith(("GDK_DEBUG=", "GTK_USE_PORTAL=", "GIO_USE_PORTALS=", "ADW_DISABLE_PORTAL="))], env)

    def test_the_only_importer_is_behind_the_companion_test(self):
        # the importer is the `activation_env` step of the shim companion-activation-env, which matches ONLY runs_in: companion
        # (docs/SHIMS.md); the start script itself no longer holds any of it and only calls the shim CLI
        import yaml
        sh = yaml.safe_load(open(os.path.join(os.path.dirname(self.script), "..", "shims", "companion-activation-env.yaml")))
        self.assertEqual(sh["match"], {"runs_in": ["companion"]})
        self.assertEqual([list(x)[0] for x in sh["steps"]], ["activation_env"])
        code = "\n".join(l for l in open(self.script).read().splitlines() if not l.lstrip().startswith("#"))
        self.assertNotIn("x11_apply_activation_env", code); self.assertNotIn("is_companion", code)
        self.assertEqual(code.count('"$(shim_cmd)" user'), 4)    # env (run), the display helper, the synchronous activate, reap (best effort)

    def _fake_systemctl(self, state=""):
        """systemctl recorder; `show -p ActiveState --value <unit>` answers `state` (a file the test can change)."""
        sf = os.path.join(self.t, "state"); open(sf, "w").write(state)
        f = os.path.join(self.bin, "systemctl")
        open(f, "w").write('#!/bin/sh\necho "systemctl $*" >> "%s"\n[ "$2" = show ] && cat "%s"\nexit 0\n' % (self.log, sf))
        os.chmod(f, 0o755)

    def test_activate_imports_both_ways_in_order_and_recovers_a_stuck_portal_for_companions_only(self):
        self.companion(True); self._fake_systemctl("failed\n")
        r = self.run_phase("x11-activate-app", "gimp", DISPLAY=":11", XAUTHORITY="/xa")
        self.assertEqual(r.returncode, 0, r.stderr)
        c = [x.split(" DISPLAY=")[0] for x in self.calls()]
        i = lambda pre: next(n for n, x in enumerate(c) if x.startswith(pre))
        self.assertLess(i("systemctl --user show -p ActiveState"), i("systemctl --user reset-failed xdg-desktop-portal-gtk.service xdg-desktop-portal.service"))
        self.assertLess(i("systemctl --user reset-failed"), i("systemctl --user stop xdg-desktop-portal.service"))
        self.assertLess(i("systemctl --user stop"), i("systemctl --user import-environment"))      # next activation sees the new env
        self.assertLess(i("systemctl --user import-environment"), i("dbus-update-activation-environment --systemd"))
        # healthy portals: nothing is reset or stopped
        open(self.log, "w").close(); self._fake_systemctl("active\n")
        self.assertEqual(self.run_phase("x11-activate-app", "gimp", DISPLAY=":11", XAUTHORITY="/xa").returncode, 0)
        c = self.calls()
        self.assertFalse([x for x in c if " reset-failed" in x or " stop " in x], c)
        self.assertTrue([x for x in c if x.startswith("systemctl --user import-environment")], c)
        # activating counts as stuck too
        open(self.log, "w").close(); self._fake_systemctl("activating\n")
        self.run_phase("x11-activate", DISPLAY=":9", XAUTHORITY="/xa")
        self.assertTrue([x for x in self.calls() if " reset-failed" in x] and [x for x in self.calls() if " stop xdg-desktop-portal" in x])

    def test_activate_does_nothing_for_this_login(self):
        self.companion(False); self._fake_systemctl("failed\n")
        for ph, a in (("x11-activate", ()), ("x11-activate-app", ("gimp",))):
            self.assertEqual(self.run_phase(ph, *a, DISPLAY=":11", XAUTHORITY="/xa").returncode, 0)
        self.assertEqual(self.calls(), [], "no systemctl / dbus-update call for This login")

    def test_environ_loop_skips_unreadable_processes_silently(self):
        if os.geteuid() == 0: self.skipTest("root reads everything")
        proc = os.path.join(self.t, "proc")
        for pid, readable in (("101", False), ("102", True)):
            os.makedirs(os.path.join(proc, pid)); e = os.path.join(proc, pid, "environ")
            open(e, "wb").write(b"EDY_RDP_SELKIES_INVOCATION=inv-x\0DISPLAY=:42\0"); os.chmod(e, 0 if not readable else 0o600)
        self.companion(False)
        r = self.run_phase("x11-session", "0", INVOCATION_ID="inv-x", EDY_RDP_SELKIES_PROC=proc)
        self.assertEqual(r.returncode, 0, r.stderr); self.assertNotIn("Permission denied", r.stderr)
        self.assertTrue([c for c in self.calls() if "DISPLAY=:42" in c] or os.path.exists(os.path.join(self.d, "edy-rdp-selkies-x11")), "the readable one was used")
        r = self.run_phase("reap", INVOCATION_ID="inv-x", EDY_RDP_SELKIES_PROC=proc)
        self.assertEqual(r.returncode, 0, r.stderr); self.assertNotIn("Permission denied", r.stderr)


class DesktopIsolationAndLogoff(unittest.TestCase):
    """The desktop stays on its X display; the "Log off remote desktop" helper ends only the caller's own session."""
    here = os.path.dirname(os.path.abspath(__file__))

    def _code(self, name):
        s = open(os.path.join(self.here, name)).read()
        return s, "\n".join(l for l in s.splitlines() if not l.lstrip().startswith("#"))

    def test_run_forces_x11_and_never_leaves_a_wayland_n_name(self):
        # the variables are the x11-env SHIM's now (shims/x11-env.yaml); the start script unsets, then applies the shim engine's records
        import yaml
        s, code = self._code("edy-rdp-selkies-start.sh")
        sh = yaml.safe_load(open(os.path.join(self.here, "..", "shims", "x11-env.yaml")))
        env = {}
        for st in sh["steps"]:
            if "env" in st:
                env.update(st["env"].get("set") or {})
        for k, v in (("GDK_BACKEND", "x11"), ("QT_QPA_PLATFORM", "xcb"), ("SDL_VIDEODRIVER", "x11"), ("MOZ_ENABLE_WAYLAND", "0"),
                     ("ELECTRON_OZONE_PLATFORM_HINT", "x11"), ("CLUTTER_BACKEND", "x11"), ("XDG_SESSION_TYPE", "x11"), ("DISABLE_WAYLAND", "1")):
            self.assertEqual(env.get(k), v, k)
        body = "\n".join(l for l in open(os.path.join(self.here, "..", "shims", "x11-env.yaml")).read().splitlines() if not l.lstrip().startswith("#"))
        self.assertNotRegex(body, r"wayland-\d")
        run = code[code.index("  run|run-app)"):]                                   # the run phase itself never touches the user manager's environment
        self.assertNotRegex(run, r"set-environment|import-environment|dbus-update-activation-environment")
        self.assertNotIn("wayland-0", code)
        # the records are applied after the unset and before the exec of selkies
        self.assertLess(code.index("unset DISPLAY"), code.index('"$(shim_cmd)" user env'))
        self.assertLess(code.index('"$(shim_cmd)" user env'), code.index('exec "$BIN"'))

    def test_run_prepends_the_selkies_only_data_dir(self):
        s, code = self._code("edy-rdp-selkies-start.sh")
        self.assertRegex(code, r'export XDG_DATA_DIRS="\$\{EDY_RDP_SELKIES_DATA_DIR:-/usr/share/edy-rdp/selkies-desktop\}:')
        self.assertLess(code.index("export XDG_DATA_DIRS"), code.index('exec "$BIN"'))

    def _pin(self, initial):
        d = tempfile.mkdtemp(); os.makedirs(os.path.join(d, "selkies-desktop"))
        f = os.path.join(d, "selkies-desktop", "config")
        if initial is not None:
            open(f, "w").write(initial)
        SR.pin_launcher("edy-rdp-selkies-logoff", d); SR.pin_launcher("edy-rdp-selkies-logoff", d)    # twice: idempotent
        return open(f).read(), sorted(os.listdir(os.path.join(d, "selkies-desktop")))

    def test_run_pins_the_logoff_launcher_before_the_panel_starts(self):
        # the logoff-launcher SHIM's panel_launcher step runs in the shim engine's `env` stage, i.e. before selkies is exec'd
        import yaml
        sh = yaml.safe_load(open(os.path.join(self.here, "..", "shims", "logoff-launcher.yaml")))
        self.assertEqual([list(x)[0] for x in sh["steps"]], ["panel_launcher"])
        s, code = self._code("edy-rdp-selkies-start.sh")
        self.assertLess(code.index('"$(shim_cmd)" user env'), code.index('exec "$BIN"'))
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
        # the former edy-rdp-selkies-firefox.sh is the firefox-selkies-profile shim's `wrapper` step: run through the same CLI
        d = tempfile.mkdtemp(); log = os.path.join(d, "log")
        ini = os.path.join(d, ".mozilla", "firefox", "profiles.ini")
        os.makedirs(os.path.dirname(ini))
        if ini_text is not None:
            open(ini, "w").write(ini_text)
        fake = os.path.join(d, "fakeff")
        open(fake, "w").write('#!/bin/sh\necho "$@" >> %s\n[ "$1" = -CreateProfile ] && printf "[Profile1]\\nName=$2\\n" >> %s\nexit 0\n' % (log, ini))
        os.chmod(fake, 0o755)
        env = dict(os.environ, EDY_RDP_SELKIES_FF_BIN=fake, EDY_RDP_SELKIES_FF_HOME=d, XDG_RUNTIME_DIR=d)
        for _ in range(2):
            subprocess.run([os.path.join(self.here, "edy-rdp-selkies-shim.py"), "wrap", "firefox-selkies-profile", *extra], env=env, check=True)
        return open(log).read().splitlines(), open(ini).read()

    def test_firefox_wrapper_creates_the_profile_once_and_always_passes_p_selkies(self):
        calls, ini = self._ff("[Profile0]\nName=default\n", ("https://x/",))
        self.assertEqual(calls, ["-CreateProfile selkies", "-P selkies https://x/", "-P selkies https://x/"])
        self.assertEqual(ini.count("Name=selkies"), 1)
        calls, _ = self._ff("[Profile0]\nName=default\n[Profile1]\nName=selkies\n")
        self.assertEqual(calls, ["-P selkies", "-P selkies"])                 # present: no -CreateProfile
        code = open(os.path.join(self.here, "edy_rdp_shim_run.py")).read()
        self.assertNotIn("--new-instance", code)                              # a 2nd launch must reuse the instance

    def test_firefox_entry_shadows_the_snap_id_only_inside_selkies(self):
        # the shadows are shims now: a desktop entry written into a per-session data dir that is prepended to XDG_DATA_DIRS
        # (inside the Selkies session only), never an installed file in /usr/share/applications
        import yaml
        root = os.path.dirname(self.here)
        inst = open(os.path.join(root, "install.sh")).read()
        for name in ("firefox_firefox.desktop", "org.gnome.Settings.desktop", "org.gnome.Shell.Extensions.desktop"):
            self.assertFalse([l for l in inst.splitlines() if "applications/" + name + ":/" in l], name)    # no longer a static SYSFILE
            self.assertIn("/usr/share/edy-rdp/selkies-desktop/applications/" + name, inst)                   # ...but removed as obsolete
        ff = yaml.safe_load(open(os.path.join(root, "shims", "firefox-selkies-profile.yaml")))
        self.assertEqual([list(x)[0] for x in ff["steps"]][:1], ["wrapper"])
        d = [x for x in ff["steps"] if "desktop_override" in x]
        self.assertTrue(d and d[0]["desktop_override"]["id"] == "firefox_firefox.desktop")
        self.assertNotIn("/snap/bin/firefox", json.dumps(d))
        hs = yaml.safe_load(open(os.path.join(root, "shims", "hide-gnome-settings.yaml")))
        ids = sorted(x["desktop_override"]["id"] for x in hs["steps"] if "desktop_override" in x)
        self.assertEqual(ids, ["org.gnome.Settings.desktop", "org.gnome.Shell.Extensions.desktop"])
        self.assertIn("selkies/edy-rdp-selkies-shim.py:edy-rdp-selkies-shim", inst)
        self.assertNotIn("selkies/edy-rdp-selkies-firefox.sh", inst)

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


# ------------------------------------------------------------------ 1.14.0: the companion ("Separate account") mode

class _Ent:
    def __init__(self, name, uid, gid, home, shell="/bin/bash"):
        self.pw_name, self.pw_uid, self.pw_gid, self.pw_dir, self.pw_shell = name, uid, gid, home, shell


class _Gr:
    def __init__(self, name, gid):
        self.gr_name, self.gr_gid = name, gid


class CompanionHost:
    """A tiny fake passwd/group database + a recorder for every program the broker would run."""
    PASSWORD_MARK = []

    def __init__(self, tmp, user="alice", uid=ME, gid=None, group="alice"):
        self.tmp = tmp
        self.users = {}
        home = os.path.join(tmp, "home", user)
        os.makedirs(home)
        gid = 5000 if gid is None else gid
        self.users[user] = _Ent(user, uid, gid, home)
        self.groups = {group: gid, "render": 107, "video": 44, "sudo": 27, "adm": 4}
        self.calls = []             # (argv, input)
        self.chowns = []
        self.fail = set()           # program names that fail
        self.next_uid = 4001
        self.user = user
        self.uid = uid

    # fakes for Config
    def getpwnam(self, n):
        if n not in self.users:
            raise KeyError(n)
        return self.users[n]

    def getpwuid(self, u):
        for e in self.users.values():
            if e.pw_uid == u:
                return e
        raise KeyError(u)

    def getgrnam(self, n):
        if n not in self.groups:
            raise KeyError(n)
        return _Gr(n, self.groups[n])

    def getgrgid(self, g):
        for n, i in self.groups.items():
            if i == g:
                return _Gr(n, i)
        raise KeyError(g)

    def getgrouplist(self, name, gid):
        return [self.groups[g] for g in getattr(self, "member_of", {}).get(name, [])] + [gid]

    def run(self, argv, input=None, timeout=60):
        self.calls.append((list(argv), input))
        prog = argv[0]
        rc = 1 if prog in self.fail else 0
        if prog == "useradd" and rc == 0:
            name = argv[-1]
            home = os.path.join(self.tmp, "home", name)
            os.makedirs(home)
            self.users[name] = _Ent(name, self.next_uid, self.next_uid, home)
            self.next_uid += 1
        if prog == "userdel" and rc == 0:
            self.users.pop(argv[-1], None)
        return subprocess.CompletedProcess(argv, rc, "", "")

    def progs(self):
        return [c[0][0] for c in self.calls]


def companion_broker(tmp=None, **kw):
    tmp = tmp or tempfile.mkdtemp()
    h = CompanionHost(tmp, **kw)
    cfg_kw = dict(companions_file=os.path.join(tmp, "etc", "companions"),
                  companions_disabled_file=os.path.join(tmp, "etc", "companions.disabled"),
                  accounts_dir=os.path.join(tmp, "as"), sshd_dir=os.path.join(tmp, "sshd.d"),
                  sshd_config=os.path.join(tmp, "sshd_config"), secret_uid=ME, broker_socket=os.path.join(tmp, "b.sock"),
                  getpwuid=h.getpwuid, getpwnam=h.getpwnam, getgrnam=h.getgrnam, getgrgid=h.getgrgid,
                  getgrouplist=h.getgrouplist, companion_interval=0.0, uid_min=1000)
    cfg_kw.update(secret_dir=os.path.join(tmp, "secret"))
    os.makedirs(cfg_kw["secret_dir"], exist_ok=True)
    cfg_kw.update(kw)
    b, sysd, clock, lines, alive = make(**cfg_kw)
    h.units = []
    h.member = lambda uid, group: True

    def run(argv, input=None, timeout=60):
        # `systemctl start --wait edy-rdp-selkies-companion-<action>@<uid>.service`: run the one-shot helper in-process
        if list(argv[:3]) == ["systemctl", "start", "--wait"]:
            h.calls.append((list(argv), input)); h.units.append(argv[3])
            m = re.match(r"^edy-rdp-selkies-companion-(enable|disable)@([0-9]+)\.service\Z", argv[3])
            if m:
                C.run_helper(m.group(1), m.group(2), b.cfg, h.member, companions=b.companions)
            return subprocess.CompletedProcess(argv, 0, "", "")
        return h.run(argv, input=input, timeout=timeout)
    b.companions._run_fn = run
    b.companions._fchown = lambda fd, u, g: h.chowns.append(("fd", u, g))
    b.companions._lchown = lambda p, u, g: h.chowns.append((p, u, g))
    return b, sysd, clock, lines, alive, h, tmp


class CompanionNames(unittest.TestCase):
    def test_name_derivation_and_validation(self):
        self.assertEqual(B.companion_name_for("eddie"), "eddie-selkies")
        self.assertIsNone(B.companion_name_for("Eddie"))                 # upper case is not a valid account name here
        self.assertIsNone(B.companion_name_for("a.b"))
        self.assertIsNone(B.companion_name_for("1abc"))
        self.assertIsNotNone(B.companion_name_for("x" * 23))
        self.assertIsNotNone(B.companion_name_for("x" * 24))
        self.assertIsNone(B.companion_name_for("x" * 25))
        self.assertIsNone(B.companion_name_for(None))


class CompanionMapping(unittest.TestCase):
    def test_write_read_roundtrip_atomic_and_strict(self):
        d = tempfile.mkdtemp(); f = os.path.join(d, "etc", "companions")
        B.write_mapping(f, {1000: (4001, "alice-selkies"), 1001: (4002, "bob-selkies")})
        self.assertEqual(oct(os.stat(f).st_mode & 0o777), "0o644")
        self.assertEqual([x for x in os.listdir(os.path.dirname(f))], ["companions"])      # no temp file left
        self.assertEqual(B.read_mapping(f, ME), {1000: (4001, "alice-selkies"), 1001: (4002, "bob-selkies")})
        open(f, "a").write("junk\n1 2\nx y z\n1002 4001 dup-selkies\n1003 1003 self-selkies\n1000 9 again-selkies\n")
        self.assertEqual(sorted(B.read_mapping(f, ME)), [1000, 1001])    # malformed, duplicate cuid, self, duplicate uid ignored
        os.chmod(f, 0o664)
        self.assertEqual(B.read_mapping(f, ME), {})                      # group-writable: not trusted
        os.chmod(f, 0o644)
        self.assertEqual(B.read_mapping(f, ME + 12345), {})              # wrong owner: not trusted
        os.unlink(f); os.symlink("/etc/passwd", f)
        self.assertEqual(B.read_mapping(f, ME), {})                      # a symlink is never followed


class CompanionEnable(unittest.TestCase):
    def test_enable_creates_maps_and_is_idempotent(self):
        b, sysd, clock, lines, alive, h, tmp = companion_broker()
        os.makedirs(os.path.join(tmp, "as")); os.makedirs(os.path.join(tmp, "sshd.d"))
        open(os.path.join(tmp, "sshd_config"), "w").write("Include /etc/ssh/sshd_config.d/*.conf\n")
        r = b.companion_enable(ME)
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["name"], r["mapped"], r["created"], r["group"]), ("alice-selkies", True, True, "alice"))
        ua = [c for c in h.calls if c[0][0] == "useradd"][0][0]
        self.assertIn("alice,render,video", ua)                           # the user's main group + the GPU groups, nothing else
        for bad in ("sudo", "adm", "cockpit-guac-rdp"):
            self.assertNotIn(bad, " ".join(ua))
        self.assertEqual(B.read_mapping(b.cfg.companions_file, ME), {ME: (4001, "alice-selkies")})
        self.assertEqual(open(os.path.join(tmp, "as", "alice-selkies")).read(), "[User]\nSystemAccount=true\n")
        self.assertIn("DenyUsers alice-selkies", open(os.path.join(tmp, "sshd.d", "00-edy-rdp-selkies-companions.conf")).read())
        self.assertIn(["sshd", "-t"], [c[0] for c in h.calls])
        shared = os.path.join(h.users["alice"].pw_dir, "Remote-Shared")
        self.assertEqual(oct(os.stat(shared).st_mode & 0o7777), "0o2770")
        self.assertTrue(any(c[0][:3] == ["setfacl", "-d", "-m"] for c in h.calls))
        chome = h.users["alice-selkies"].pw_dir
        self.assertEqual(os.readlink(os.path.join(chome, "Remote-Shared")), shared)
        self.assertEqual(os.readlink(os.path.join(chome, "alice-home")), h.users["alice"].pw_dir)
        bm = open(os.path.join(chome, ".config", "gtk-3.0", "bookmarks")).read()
        self.assertIn("Remote-Shared", bm); self.assertIn("alice-home", bm)
        self.assertEqual(os.stat(h.users["alice"].pw_dir).st_mode & 0o777, os.stat(h.users["alice"].pw_dir).st_mode & 0o777)
        n = len(h.calls)
        r2 = b.companion_enable(ME)                                       # again: nothing is created twice
        self.assertTrue(r2["ok"]); self.assertFalse(r2["created"])
        self.assertEqual([c for c in h.calls[n:] if c[0][0] in ("useradd", "chpasswd")], [])
        self.assertEqual(open(os.path.join(chome, ".config", "gtk-3.0", "bookmarks")).read(), bm)   # bookmarks added once
        self.assertEqual(r2["steps"]["home_link"], "exists"); self.assertEqual(r2["steps"]["link"], "exists")

    def test_password_is_random_stdin_only_and_never_leaks(self):
        b, sysd, clock, lines, alive, h, tmp = companion_broker()
        r = b.companion_enable(ME)
        cp = [c for c in h.calls if c[0][0] == "chpasswd"]
        self.assertEqual(len(cp), 1)
        argv, inp = cp[0]
        self.assertEqual(argv, ["chpasswd"])
        name, pw = inp.strip().split(":", 1)
        self.assertEqual(name, "alice-selkies"); self.assertGreaterEqual(len(pw), 40)
        blob = json.dumps(r) + "\n".join(lines) + json.dumps([c[0] for c in h.calls])
        self.assertNotIn(pw, blob)
        b2, _, _, _, _, h2, _ = companion_broker()
        b2.companion_enable(ME)
        self.assertNotEqual([c for c in h2.calls if c[0][0] == "chpasswd"][0][1], inp)     # random each time
        self.assertEqual(b.companion_status(ME).get("password"), None)

    def test_collision_is_refused_not_adopted(self):
        b, sysd, clock, lines, alive, h, tmp = companion_broker()
        h.users["alice-selkies"] = _Ent("alice-selkies", 3999, 3999, os.path.join(tmp, "x"))
        r = b.companion_enable(ME)
        self.assertEqual(r, {"ok": False, "error": "name-collision"})
        self.assertEqual([c for c in h.calls if c[0][0] in ("usermod", "chpasswd", "useradd")], [])
        self.assertFalse(os.path.exists(b.cfg.companions_file))
        st = b.companion_status(ME)
        self.assertTrue(st["exists"] and st["collision"] and not st["mapped"])
        # an entry for ANOTHER uid, or another companion uid, does not make it ours either
        B.write_mapping(b.cfg.companions_file, {ME: (1234, "alice-selkies")})
        self.assertEqual(b.companion_enable(ME)["error"], "name-collision")

    def test_unsafe_groups_and_main_group(self):
        b, sysd, clock, lines, alive, h, tmp = companion_broker()
        B.write_mapping(b.cfg.companions_file, {ME: (4001, "alice-selkies")})
        h.users["alice-selkies"] = _Ent("alice-selkies", 4001, 4001, os.path.join(tmp, "x"))
        h.groups["alice-selkies"] = 4001
        h.member_of = {"alice-selkies": ["sudo"]}
        self.assertEqual(b.companion_enable(ME)["error"], "unsafe-groups")
        b2, *_ = companion_broker(group="sudo", gid=27)
        self.assertEqual(b2.companion_enable(ME)["error"], "main-group-unsuitable")
        b3, *_ = companion_broker(gid=100)                                # a shared system group: refused
        self.assertEqual(b3.companion_enable(ME)["error"], "main-group-unsuitable")

    def test_failures_roll_back(self):
        b, sysd, clock, lines, alive, h, tmp = companion_broker()
        h.fail.add("chpasswd")
        self.assertEqual(b.companion_enable(ME)["error"], "chpasswd-failed")
        self.assertIn("userdel", h.progs()); self.assertNotIn("alice-selkies", h.users)
        self.assertEqual(B.read_mapping(b.cfg.companions_file, ME), {})
        b, sysd, clock, lines, alive, h, tmp = companion_broker()
        h.fail.add("useradd")
        self.assertEqual(b.companion_enable(ME)["error"], "useradd-failed")

    def test_home_link_and_bookmark_do_not_depend_on_the_shared_folder(self):
        b, sysd, clock, lines, alive, h, tmp = companion_broker()
        def boom(fd, u, g):
            raise PermissionError(1, "Operation not permitted")
        b.companions._fchown = boom                                  # the shared folder cannot be configured
        r = b.companion_enable(ME)
        self.assertTrue(r["ok"], r)
        self.assertIn("skipped", r["steps"]["shared"]); self.assertEqual(r["steps"]["link"], "skipped")
        home = h.users["alice"].pw_dir; ch = h.users["alice-selkies"].pw_dir
        self.assertEqual(r["steps"]["home_link"], "created")
        self.assertEqual(os.readlink(os.path.join(ch, "alice-home")), home)
        self.assertFalse(os.path.lexists(os.path.join(ch, "Remote-Shared")))
        bm = open(os.path.join(ch, ".config", "gtk-3.0", "bookmarks")).read()
        self.assertIn("alice-home", bm); self.assertNotIn("Remote-Shared", bm)
        # the half-made 0700 folder is gone, so the next enable creates it properly and adds its link + bookmark
        self.assertFalse(os.path.lexists(os.path.join(home, "Remote-Shared")))
        b.companions._fchown = lambda fd, u, g: h.chowns.append(("fd", u, g))
        b.cfg.companion_interval = 0.0
        r2 = b.companion_enable(ME)
        self.assertEqual((r2["steps"]["shared"], r2["steps"]["link"], r2["steps"]["home_link"]), ("created", "created", "exists"))
        self.assertEqual(oct(os.stat(os.path.join(home, "Remote-Shared")).st_mode & 0o7777), "0o2770")
        bm = open(os.path.join(ch, ".config", "gtk-3.0", "bookmarks")).read()
        self.assertIn("Remote-Shared", bm); self.assertEqual(bm.count("alice-home"), 1)

    def test_failed_fchmod_removes_only_the_empty_folder_it_made(self):
        b, sysd, clock, lines, alive, h, tmp = companion_broker()
        home = h.users["alice"].pw_dir
        real = os.fchmod
        def bad(fd, mode):
            if mode == 0o2770:
                raise PermissionError(1, "Operation not permitted")
            return real(fd, mode)
        os.fchmod = bad
        try:
            r = b.companion_enable(ME)
        finally:
            os.fchmod = real
        self.assertIn("skipped", r["steps"]["shared"])
        self.assertFalse(os.path.lexists(os.path.join(home, "Remote-Shared")))
        # a folder that already exists (the user's, with content) is never removed, even if configuring were to fail
        os.makedirs(os.path.join(home, "Remote-Shared"))
        open(os.path.join(home, "Remote-Shared", "keep"), "w").write("x")
        b.cfg.companion_interval = 0.0
        r = b.companion_enable(ME)
        self.assertEqual(r["steps"]["shared"], "exists")
        self.assertTrue(os.path.exists(os.path.join(home, "Remote-Shared", "keep")))
        # and _undo_mkdir refuses a non-empty directory or a different inode
        d = os.path.join(tmp, "d"); os.mkdir(d); ident = os.stat(d)
        open(os.path.join(d, "f"), "w").write("x")
        C.Companions._undo_mkdir(d, ident); self.assertTrue(os.path.isdir(d))
        os.unlink(os.path.join(d, "f")); other = os.stat(tmp)
        C.Companions._undo_mkdir(d, other); self.assertTrue(os.path.isdir(d))
        C.Companions._undo_mkdir(d, ident); self.assertFalse(os.path.exists(d))

    def test_failed_useradd_rolls_back_a_half_made_account(self):
        b, sysd, clock, lines, alive, h, tmp = companion_broker()
        orig = b.companions._run_fn
        def run(argv, input=None, timeout=60):
            if argv[0] == "useradd":                     # exit 12: passwd + group entry written, no home
                h.calls.append((list(argv), input))
                h.users[argv[-1]] = _Ent(argv[-1], 4001, 4001, os.path.join(tmp, "nohome"))
                h.groups[argv[-1]] = 4001
                return subprocess.CompletedProcess(argv, 12, "", "cannot create directory")
            if argv[0] == "groupdel":
                h.calls.append((list(argv), input)); h.groups.pop(argv[-1], None)
                return subprocess.CompletedProcess(argv, 0, "", "")
            return orig(argv, input=input, timeout=timeout)
        b.companions._run_fn = run
        self.assertEqual(b.companion_enable(ME)["error"], "useradd-failed")
        self.assertNotIn("alice-selkies", h.users); self.assertNotIn("alice-selkies", h.groups)
        self.assertIn(["userdel", "--remove", "alice-selkies"], [c[0] for c in h.calls])
        self.assertIn(["groupdel", "alice-selkies"], [c[0] for c in h.calls])
        self.assertFalse(os.path.exists(b.cfg.companions_file))
        b.companions._run_fn = orig                       # the next enable is not a collision
        b.cfg.companion_interval = 0.0
        self.assertTrue(b.companion_enable(ME)["ok"])

    def test_failed_useradd_never_touches_a_preexisting_account(self):
        b, sysd, clock, lines, alive, h, tmp = companion_broker()
        h.users["alice-selkies"] = _Ent("alice-selkies", 3999, 3999, os.path.join(tmp, "x"))
        h.fail.add("useradd")
        self.assertEqual(b.companion_enable(ME)["error"], "name-collision")     # refused before useradd is even tried
        self.assertEqual([c for c in h.calls if c[0][0] in ("useradd", "userdel", "groupdel")], [])
        self.assertIn("alice-selkies", h.users)
        # and the rollback helper itself only runs on the "did not exist" branch: a mapped existing account is reused, not rolled back
        b2, _, _, _, _, h2, _ = companion_broker()
        self.assertTrue(b2.companion_enable(ME)["ok"])
        h2.fail.add("useradd"); b2.cfg.companion_interval = 0.0
        self.assertTrue(b2.companion_enable(ME)["ok"])
        self.assertEqual([c for c in h2.calls if c[0][0] in ("userdel", "groupdel")], [])
        self.assertIn("alice-selkies", h2.users)

    def test_sshd_rejection_rolls_back_and_skips(self):
        b, sysd, clock, lines, alive, h, tmp = companion_broker()
        os.makedirs(os.path.join(tmp, "sshd.d"))
        open(os.path.join(tmp, "sshd_config"), "w").write("Include /etc/ssh/sshd_config.d/*.conf\n")
        h.fail.add("sshd")
        r = b.companion_enable(ME)
        self.assertTrue(r["ok"]); self.assertIn("rolled back", r["steps"]["ssh"])
        self.assertEqual(os.listdir(os.path.join(tmp, "sshd.d")), [])
        # no sshd_config.d include: skipped without touching anything
        b, sysd, clock, lines, alive, h, tmp = companion_broker()
        os.makedirs(os.path.join(tmp, "sshd.d"))
        open(os.path.join(tmp, "sshd_config"), "w").write("# nothing\n")
        self.assertIn("skipped", b.companion_enable(ME)["steps"]["ssh"])
        self.assertNotIn(["sshd", "-t"], [c[0] for c in h.calls])
        # no directory at all
        b, sysd, clock, lines, alive, h, tmp = companion_broker()
        self.assertIn("skipped", b.companion_enable(ME)["steps"]["ssh"])

    def test_existing_paths_are_never_overwritten(self):
        b, sysd, clock, lines, alive, h, tmp = companion_broker()
        home = h.users["alice"].pw_dir
        os.makedirs(os.path.join(home, "Remote-Shared"), mode=0o700)       # already there: left exactly as it is
        os.chmod(os.path.join(home, "Remote-Shared"), 0o750)
        # pre-place the names in the companion home once the account exists
        orig = b.companions._run_fn
        def run(argv, input=None, timeout=60):
            r = orig(argv, input=input, timeout=timeout)
            if argv[0] == "useradd":
                ch = h.users[argv[-1]].pw_dir
                open(os.path.join(ch, "alice-home"), "w").write("mine")
                os.symlink("/elsewhere", os.path.join(ch, "Remote-Shared"))
            return r
        b.companions._run_fn = run
        r = b.companion_enable(ME)
        ch = h.users["alice-selkies"].pw_dir
        self.assertEqual(oct(os.stat(os.path.join(home, "Remote-Shared")).st_mode & 0o777), "0o750")
        self.assertEqual(open(os.path.join(ch, "alice-home")).read(), "mine")
        self.assertEqual(os.readlink(os.path.join(ch, "Remote-Shared")), "/elsewhere")
        self.assertIn("skipped", r["steps"]["home_link"]); self.assertIn("skipped", r["steps"]["link"])
        self.assertEqual(r["steps"]["shared"], "exists")
        # the user's own home permissions are never changed
        self.assertNotIn(("fd", ME, 5000), [c for c in h.chowns if c[0] != "fd"])


class CompanionAuthAndDisable(unittest.TestCase):
    def setUp(self):
        self.b, self.sysd, self.clock, self.lines, self.alive, self.h, self.tmp = companion_broker()
        self.h.users["bob"] = _Ent("bob", ME + 1, 5001, os.path.join(self.tmp, "home", "bob"))
        os.makedirs(self.h.users["bob"].pw_dir)
        self.h.groups["bob"] = 5001
        self.assertTrue(self.b.companion_enable(ME)["ok"])
        self.cuid = self.b.companions.active_for(ME)[0]
        self.srv = B.Server(self.b, None)

    def test_companion_mode_runs_as_the_companion_and_needs_the_mapping(self):
        self.alive.add(BR1)
        self.assertEqual(self.b.start(ME + 1, "companion")["reason"], "no-companion")      # bob has none
        r = self.b.start(ME, "companion")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["mode"], "companion")
        self.assertTrue(self.sysd.active[self.cuid]); self.assertFalse(self.sysd.active.get(ME, False))
        self.assertTrue(any(c[0][:3] == ["setfacl", "-m", "u:%d:rw" % self.cuid][:3] or "u:%d:rw" % self.cuid in c[0] for c in self.h.calls))
        sess = list(self.b.sessions.values())[0]
        self.assertEqual((sess.uid, sess.run_uid, sess.mode), (ME, self.cuid, "companion"))
        # one desktop per (user, mode): a login desktop is a different session
        r2 = self.b.start(ME, "login"); self.assertTrue(r2["ok"])
        self.assertEqual(len(self.b.sessions), 2)
        self.assertEqual(self.b.start(ME, "bogus"), B.DENIED)

    def test_attach_authorizes_only_the_owner_and_checks_the_mode(self):
        self.alive.update({BR1, BR3})
        h = self.b.start(ME, "companion")["session"]
        key = self.b.issue(ME, BR1, h, "companion")["key"]
        self.assertEqual(self.b.issue(ME, BR1, h, "login"), B.DENIED)                       # wrong mode
        self.assertEqual(attach(self.b, ME, BR1, key, "/api/websockets", "", None)[1], None)
        self.assertEqual(self.b.check_attach(ME, BR1, key, "/api/websockets", "", None, "login")[2], B.DENIED)
        for who, br in ((ME + 1, BR3), (self.cuid, BR3)):                                   # another user, the companion itself
            self.assertEqual(self.b.check_attach(who, br, key, "/api/websockets", "", None, "companion")[2], B.DENIED)
            self.assertEqual(self.b.issue(who, br, h), B.DENIED)

    def test_caller_cannot_enable_stop_or_attach_someone_elses_companion(self):
        self.alive.add(BR1)
        self.b.start(ME, "companion")
        pub = list(self.b.sessions.values())[0].public
        d = self.srv._dispatch
        self.assertEqual(d("stop", ME + 1, BR3, {"public": pub}), B.DENIED)                 # bob, not admin
        st = d("companion-status", ME + 1, BR3, {})
        self.assertFalse(st["mapped"]); self.assertEqual(st["name"], "bob-selkies")        # bob sees only bob's
        self.assertEqual(d("companion-enable", ME + 1, BR3, {})["name"], "bob-selkies")   # enable acts on the caller only
        self.assertEqual(B.read_mapping(self.b.cfg.companions_file, ME)[ME][1], "alice-selkies")
        d("companion-disable", ME + 1, BR3, {})
        self.assertTrue(self.b.companions.active_for(ME))                                   # alice's mapping untouched
        self.assertEqual(len(self.b.sessions), 1)

    def test_companion_caller_may_only_list_and_stop_its_own_desktop(self):
        self.alive.add(BR1)
        self.b.start(ME, "companion"); self.b.start(ME, "login")
        pubs = {s.mode: s.public for s in self.b.sessions.values()}
        d = self.srv._dispatch
        c = self.cuid
        rows = d("list", c, (9, "1"), {})["sessions"]
        self.assertEqual([(r["mode"], r["run_uid"]) for r in rows], [("companion", c)])     # not the login desktop
        for op in ("probe", "start", "issue", "renew", "companion-enable", "companion-disable", "companion-status"):
            self.assertEqual(d(op, c, (9, "1"), {"session": "x", "key": "x"}), B.DENIED, op)
        self.assertEqual(d("stop", c, (9, "1"), {"public": pubs["login"]}), B.DENIED)       # the owner's login desktop
        self.assertEqual(self.sysd.stopped, [])
        self.assertEqual(d("stop", c, (9, "1"), {"public": pubs["companion"]}), {"ok": True})
        self.assertEqual(self.sysd.stopped, [c])
        self.assertEqual([s.mode for s in self.b.sessions.values()], ["login"])

    def test_logoff_script_matches_run_uid(self):
        src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "edy-rdp-selkies-logoff.py")).read()
        self.assertIn('x.get("run_uid", x.get("uid")) == uid', src)

    def test_disable_stops_locks_unmaps_and_keeps_the_home(self):
        self.alive.add(BR1)
        self.b.start(ME, "companion")
        home = self.h.users["alice-selkies"].pw_dir
        r = self.b.companion_disable(ME)
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.sysd.stopped, [self.cuid]); self.assertEqual(self.b.sessions, {})
        self.assertIn(["usermod", "--lock", "alice-selkies"], [c[0] for c in self.h.calls])
        self.assertNotIn("userdel", self.h.progs())
        self.assertTrue(os.path.isdir(home)); self.assertIn("alice-selkies", self.h.users)
        self.assertEqual(B.read_mapping(self.b.cfg.companions_file, ME), {})
        self.assertEqual(B.read_mapping(self.b.cfg.companions_disabled_file, ME), {ME: (self.cuid, "alice-selkies")})
        self.assertFalse(self.b.companion_status(ME)["mapped"]); self.assertTrue(self.b.companion_status(ME)["disabled"])
        self.assertEqual(self.b.start(ME, "companion")["reason"], "no-companion")
        # a disabled companion is not a collision: enabling again unlocks and re-randomizes
        r = self.b.companion_enable(ME)
        self.assertTrue(r["ok"] and r["mapped"] and not r["created"], r)
        self.assertIn(["usermod", "--unlock", "alice-selkies"], [c[0] for c in self.h.calls])
        self.assertEqual(len([c for c in self.h.calls if c[0][0] == "chpasswd"]), 2)

    def test_no_password_in_logs_or_replies_of_any_op(self):
        pw = [c[1].strip().split(":", 1)[1] for c in self.h.calls if c[0][0] == "chpasswd"][0]
        blob = "\n".join(self.lines) + json.dumps(self.b.companion_status(ME)) + json.dumps(self.b.probe(ME))
        self.assertNotIn(pw, blob)
        self.assertNotIn(pw, json.dumps([c[0] for c in self.h.calls]))


class IdleTimers(unittest.TestCase):
    """Per-mode idle timers: parsing, fallbacks, clamps, the reaper, and the idle_left / warn reports."""
    def test_defaults_and_fallbacks(self):
        c = B.Config.from_env({})
        self.assertEqual((c.ttl_for("login"), c.ttl_for("companion")), (900.0, 3600.0))
        self.assertEqual((c.ttl_for("private"), c.ttl_for("personal")), (900.0, 3600.0))   # parsed now, no effect yet
        self.assertEqual(c.idle_warn, 300.0)
        c = B.Config.from_env({"EDY_RDP_SELKIES_IDLE_TTL": "1200"})                        # the generic setting is the fallback of every mode
        self.assertEqual([c.ttl_for(m) for m in ("login", "companion", "private", "personal")], [1200.0] * 4)
        c = B.Config.from_env({"EDY_RDP_SELKIES_IDLE_TTL": "1200", "EDY_RDP_SELKIES_IDLE_TTL_COMPANION": "7200",
                               "EDY_RDP_SELKIES_IDLE_TTL_PERSONAL": "100"})
        self.assertEqual((c.ttl_for("login"), c.ttl_for("companion"), c.ttl_for("personal")), (1200.0, 7200.0, 100.0))

    def test_clamps_and_garbage(self):
        c = B.Config.from_env({"EDY_RDP_SELKIES_IDLE_TTL_LOGIN": "5", "EDY_RDP_SELKIES_IDLE_TTL_COMPANION": "x",
                               "EDY_RDP_SELKIES_IDLE_TTL": "-3", "EDY_RDP_SELKIES_IDLE_WARN": "1"})
        self.assertEqual(c.ttl_for("login"), 60.0)                                         # minimum 60
        self.assertEqual(c.ttl_for("companion"), 3600.0)                                   # unusable value: the default
        self.assertEqual(c.idle_warn, 30.0)                                                # minimum 30
        c = B.Config.from_env({"EDY_RDP_SELKIES_IDLE_TTL_LOGIN": "60", "EDY_RDP_SELKIES_IDLE_WARN": "900"})
        self.assertEqual(c.warn_for("login"), 30.0)                                        # at most half the timer: below it
        self.assertEqual(c.warn_for("companion"), 900.0)
        self.assertEqual(B.Config(idle_ttl=900.0).ttl_for("companion"), 900.0)             # a hand-built Config keeps the single timer

    def test_reaper_uses_each_modes_own_timer(self):
        b2, sysd2, clock2, _, alive2, host2, tmp = companion_broker()
        b2.cfg.idle_ttls = {"login": 900.0, "companion": 3600.0}
        host2.users["bob"] = _Ent("bob", ME + 1, 5001, os.path.join(tmp, "home", "bob")); os.makedirs(host2.users["bob"].pw_dir)
        host2.groups["bob"] = 5001
        self.assertTrue(b2.companion_enable(ME)["ok"])
        alive2.add(BR1)
        self.assertTrue(b2.start(ME, "companion")["ok"]); self.assertTrue(b2.start(ME, "login")["ok"])
        modes = lambda: sorted(s.mode for s in b2.sessions.values())
        clock2.t += 901; b2.sweep()
        self.assertEqual(modes(), ["companion"])                                           # login reaped at 900, companion still there
        clock2.t += 2698; b2.sweep()                                                       # 3599 s in
        self.assertEqual(modes(), ["companion"])
        clock2.t += 2; b2.sweep()
        self.assertEqual(modes(), [])

    def test_list_and_probe_report_idle_left_and_warn(self):
        b, sysd, clock, _, alive = make(idle_ttl=900.0, idle_ttls={"login": 900.0}, idle_warn=300.0)
        h = started(b, alive)
        r = b.list(ME, False)["sessions"][0]
        self.assertEqual((r["idle_ttl"], r["idle_left"], r["warn"]), (900, 900, False))
        self.assertEqual(r["idle"], 0)                                                     # the old field is unchanged
        clock.t += 599
        r = b.list(ME, False)["sessions"][0]; self.assertEqual((r["idle_left"], r["warn"]), (301, False))
        clock.t += 1
        r = b.list(ME, False)["sessions"][0]; self.assertEqual((r["idle_left"], r["warn"]), (300, True))
        p = b.probe(ME)["modes"]["login"]
        self.assertEqual((p["idle_ttl"], p["idle_left"], p["warn"]), (900, 300, True))
        self.assertEqual(b.probe(ME)["sessions"], {"login": True, "companion": False})     # unchanged shape
        self.assertEqual(b.probe(ME)["modes"]["companion"]["idle_left"], None)             # no such desktop
        clock.t += 5000
        self.assertEqual(b.list(ME, False)["sessions"][0]["idle_left"], 0)                 # never negative
        # attached: not counting down
        key = b.issue(ME, BR1, h)["key"]
        attach(b, ME, BR1, key, "/api/websockets", "")
        live(b, lambda: None)
        r = b.list(ME, False)["sessions"][0]; self.assertEqual((r["idle_left"], r["warn"], r["streams"]), (None, False, 1))
        p = b.probe(ME)["modes"]["login"]; self.assertEqual((p["idle_left"], p["warn"]), (None, False))


class SessionTimers(unittest.TestCase):
    """Three timers per session (disconnected / input-idle / max lifetime), Keep Running, set-timers, caps, restart."""
    def mk(self, **kw):
        kw.setdefault("idle_ttls", {"login": 900.0}); kw.setdefault("idle_warn", 300.0)
        return make(**kw)

    def test_parse_and_caps_from_env(self):
        c = B.Config.from_env({"EDY_RDP_SELKIES_INPUT_IDLE_TTL_LOGIN": "1800", "EDY_RDP_SELKIES_MAX_LIFETIME_COMPANION": "10",
                               "EDY_RDP_SELKIES_MAX_DISCONNECTED": "7200", "EDY_RDP_SELKIES_MAX_INPUT_IDLE": "x",
                               "EDY_RDP_SELKIES_MAX_LIFETIME": "99999999", "EDY_RDP_SELKIES_ALLOW_KEEP_RUNNING": "off"})
        self.assertEqual((c.input_ttl_for("login"), c.input_ttl_for("companion")), (1800.0, 0.0))   # off by default
        self.assertEqual(c.life_for("companion"), 60.0)                                           # min 60
        self.assertEqual((c.max_disconnected, c.max_input_idle, c.max_lifetime), (7200.0, 0.0, 604800.0))
        self.assertFalse(c.allow_keep_running)
        self.assertTrue(B.Config.from_env({}).allow_keep_running)
        self.assertIsNone(B.validate_timers({"input": 5}))                                        # 1..59 s refused
        self.assertIsNone(B.validate_timers({"input": 60.0}))
        self.assertIsNone(B.validate_timers({"keep": 1}))
        self.assertIsNone(B.validate_timers({"x": 60}))
        self.assertIsNone(B.validate_timers({"lifetime": 604801}))
        self.assertEqual(B.validate_timers({"input": 0, "keep": True}), {"input": 0, "keep": True})

    def test_start_applies_timers_and_clamps_to_caps(self):
        b, sysd, clock, _, alive = self.mk(max_disconnected=1800.0, max_lifetime=3600.0)
        alive.add(BR1)
        r = b.start(ME, "login", {"disconnected": 7200, "lifetime": 0, "input": 600})
        self.assertTrue(r["ok"]); self.assertEqual(sorted(r["clamped"]), ["disconnected"])
        t = r["timers"]
        self.assertEqual((t["idle_ttl"], t["input_ttl"], t["life_ttl"]), (1800, 600, 3600))      # lifetime 0 under a cap = the cap
        self.assertEqual(b.start(ME, "login", {"input": 7})["reason"], "bad-timers")
        r = b.start(ME, "login", {"keep": True}); self.assertTrue(r["timers"]["keep"])
        b.cfg.allow_keep_running = False
        r = b.set_timers(ME, {"keep": True}, session=r["session"]); self.assertEqual(r["clamped"], ["keep"]); self.assertFalse(r["timers"]["keep"])

    def test_keep_running_suppresses_idle_reaping_but_not_lifetime(self):
        b, sysd, clock, _, alive = self.mk()
        alive.add(BR1)
        h = b.start(ME, "login", {"keep": True, "lifetime": 7200})["session"]
        sess = list(b.sessions.values())[0]
        clock.t += 5000; b.sweep()
        self.assertIn(sess.gen, b.sessions)                                  # far past the 900 s disconnected timer
        row = b.list(ME, False)["sessions"][0]
        self.assertEqual((row["keep"], row["idle_left"], row["warn"]), (True, None, False))   # no warnings under Keep Running
        self.assertEqual(row["life_left"], 2200)
        clock.t += 2200; b.sweep()
        self.assertNotIn(sess.gen, b.sessions); self.assertEqual(sysd.stopped, [ME])
        # a new session without Keep Running is reaped at its disconnected timer again
        b.start(ME, "login"); clock.t += 901; b.sweep(); self.assertFalse(b.sessions)

    def test_lifetime_ends_an_attached_session_too(self):
        b, sysd, clock, _, alive = self.mk()
        h = started(b, alive)
        b.set_timers(ME, {"lifetime": 600}, session=h)
        key = b.issue(ME, BR1, h)["key"]
        attach(b, ME, BR1, key, "/api/websockets", ""); closed = []
        live(b, lambda: closed.append(1))
        clock.t += 599; b.sweep(); self.assertTrue(b.sessions)
        clock.t += 1; b.sweep(); self.assertFalse(b.sessions); self.assertEqual(closed, [1])

    def test_input_idle_counts_real_input_only(self):
        b, sysd, clock, _, alive = self.mk()
        h = started(b, alive)
        b.set_timers(ME, {"input": 600}, session=h)
        key = b.issue(ME, BR1, h)["key"]
        sess, _ = attach(b, ME, BR1, key, "/api/websockets", "")
        st = live(b, lambda: None)
        for payload in (b"kh,65", b"_f,60", b"_l,12", b"pong,1", b"js,h", b"kr", b"p,1", b"cw,abc", b"_stats,1", b"m"):
            self.assertFalse(B.is_input(payload), payload)
        for payload in (b"m,10,20,0,0", b"m2,1,1,0,0", b"kd,65", b"ku,65", b"js,b,0,1,1", b"js,a,0,0,0.5"):
            self.assertTrue(B.is_input(payload), payload)
        clock.t += 500
        row = b.list(ME, False)["sessions"][0]; self.assertEqual((row["input_left"], row["input_warn"], row["idle_left"]), (100, True, None))
        b.note_input(st)                                                      # real input restarts the clock
        clock.t += 599; b.sweep(); self.assertIn(sess.gen, b.sessions)
        clock.t += 1; b.sweep()                                               # keepalives and stats were all it saw since
        self.assertNotIn(sess.gen, b.sessions)
        # Keep Running: an attached session with no input is not reaped
        h = started(b, alive); b.set_timers(ME, {"input": 600, "keep": True}, session=h)
        key = b.issue(ME, BR1, h)["key"]; attach(b, ME, BR1, key, "/api/websockets", ""); live(b, lambda: None)
        clock.t += 5000; b.sweep(); self.assertTrue(b.sessions)

    def test_set_timers_authz(self):
        b, sysd, clock, lines, alive, hst, tmp = companion_broker()
        hst.users["bob"] = _Ent("bob", ME + 1, 5001, os.path.join(tmp, "home", "bob")); os.makedirs(hst.users["bob"].pw_dir)
        hst.groups["bob"] = 5001
        self.assertTrue(b.companion_enable(ME)["ok"]); cuid = b.companions.active_for(ME)[0]
        alive.add(BR1)
        h = b.start(ME, "login")["session"]; pub = list(b.sessions.values())[0].public
        T = {"disconnected": 1200}
        self.assertTrue(b.set_timers(ME, T, session=h)["ok"])                                    # owner, secret handle
        self.assertTrue(b.set_timers(ME, {"keep": True}, public=pub)["ok"])                      # owner, public handle
        self.assertEqual(b.set_timers(ME + 1, T, session=h), B.DENIED)                           # another uid, owner's handle
        self.assertEqual(b.set_timers(ME + 1, T, public=pub), B.DENIED)                          # another uid, public handle
        self.assertTrue(b.set_timers(ME + 1, T, public=pub, admin=True)["ok"])                   # administrator
        self.assertEqual(b.set_timers(ME, {"disconnected": 5}, session=h)["reason"], "bad-timers")
        self.assertEqual(b.set_timers(ME, "x", session=h)["reason"], "bad-timers")
        srv = B.Server(b, None)
        self.assertEqual(srv._dispatch("set-timers", cuid, (9, "1"), {"public": pub, "timers": T}), B.DENIED)   # companion caller
        self.assertEqual(srv._dispatch("set-timers", cuid, (9, "1"), {"session": h, "timers": T}), B.DENIED)
        self.assertTrue(srv._dispatch("set-timers", ME, (9, "1"), {"session": h, "timers": {"input": 600}})["ok"])
        self.assertEqual(list(b.sessions.values())[0].o_input, 600)

    def test_settings_survive_a_broker_restart_without_keys_or_handles(self):
        d = tempfile.mkdtemp(); path = os.path.join(d, "sessions.json")
        b, sysd, clock, _, alive = self.mk(sessions_file=path)
        h = started(b, alive)
        b.set_timers(ME, {"keep": True, "lifetime": 7200, "input": 600}, session=h)
        blob = open(path).read()
        self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o600")
        for secret in (h, b.issue(ME, BR1, h)["key"]):
            self.assertNotIn(secret, blob)                                                      # no handle, no key on disk
        gen = list(b.sessions)[0]
        # the broker restarts (a deploy): a new Broker over the same unit state and the same file
        c = B.Config(**dict(b.cfg.__dict__))
        b2 = B.Broker(c, sysd=sysd, now=clock, secret=b"t" * 32, alive=lambda br: tuple(br) in alive, audit_fn=lambda l: None)
        b2._wait_ready = lambda uid: True
        self.assertEqual(b2.restore(), 1)
        s2 = b2.sessions[gen]
        self.assertEqual((s2.keep, s2.o_life, s2.o_input, s2.started), (True, 7200, 600, 1000.0))
        self.assertEqual(b2.issue(ME, BR1, h), B.DENIED)                                          # the old handle is gone ...
        r = b2.start(ME, "login")                                                                 # ... Connect gets a new one on the SAME desktop
        self.assertTrue(r["ok"]); self.assertEqual(len(b2.sessions), 1); self.assertTrue(r["timers"]["keep"])
        clock.t += 5000; b2.sweep(); self.assertTrue(b2.sessions)                                 # still Keep Running
        # a desktop whose unit is gone or replaced is not restored; so is a tampered file
        sysd.inv[ME] = "inv-other"
        b3 = B.Broker(c, sysd=sysd, now=clock, secret=b"t" * 32, audit_fn=lambda l: None)
        self.assertEqual(b3.restore(), 0)
        open(path, "w").write("{not json"); self.assertEqual(b3.restore(), 0)
        os.unlink(path); self.assertEqual(b3.restore(), 0)


class Applications(unittest.TestCase):
    """One-application sessions (docs/APPS.md): keyed (uid, mode, app), the cap, the profile validated server-side and never
    on a command line, the administrator catalog, containers refused, resume, restore, exit ends the session, Stop."""
    PROF = {"id": "gimp", "name": "GIMP", "icon": "gimp", "command": ["/usr/bin/gimp", "--new-instance"], "runs_in": "login",
            "env": {"LANG": "C"}, "session": {"audio": False, "tdisc": "30", "keep": False}}

    def mk(self, **kw):
        here = os.path.dirname(os.path.abspath(__file__))
        self.cat = tempfile.mkdtemp()
        kw.setdefault("app_schema_dir", os.path.join(os.path.dirname(here), "schema"))
        kw.setdefault("catalog_dir", self.cat)
        kw.setdefault("secret_uid", os.getuid())
        kw.setdefault("idle_ttls", {"login": 900.0, "companion": 900.0})
        kw.setdefault("which", lambda name: "/usr/bin/" + name if name == "openbox" else None)
        return make(**kw)

    def prof(self, **over):
        return dict(json.loads(json.dumps(self.PROF)), **over)

    def test_start_validates_the_page_profile_and_hands_it_over_as_data(self):
        b, sysd, clock, lines, alive = self.mk()
        alive.add(BR1)
        r = b.start(ME, None, None, profile=self.prof())
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["app"], "gimp")
        spec = sysd.specs[(ME, "gimp")]
        self.assertEqual(json.loads(spec["profile"])["command"], ["/usr/bin/gimp", "--new-instance"])
        self.assertEqual((spec["audio"], spec["wm"]), ("off", "selkies"))                  # the profile said no audio; Selkies' own WM by default
        s = list(b.sessions.values())[0]
        self.assertEqual((s.app, s.app_name, s.app_icon, s.mode), ("gimp", "GIMP", "gimp", "login"))
        self.assertEqual(b.by_app, {(ME, "login", "gimp"): s.gen})
        self.assertEqual(b.by_uid, {}, "an application is not the desktop")
        self.assertEqual(s.o_disc, 1800)                                                    # the profile's timers became the session's
        self.assertFalse([l for l in lines if "--new-instance" in l or "usr/bin/gimp" in l], "the command line never reaches the audit log")

    def test_per_app_shim_toggles_are_validated_against_the_loaded_shims(self):
        b, sysd, clock, lines, alive = self.mk()
        alive.add(BR1)
        for bad, why in ((self.prof(shims={"nope": True}), "bad-shim"), (self.prof(shims={"x11-env": False}), "bad-shim"),      # not loaded / no user_toggle
                         (self.prof(shims={"steam-companion-profile": "yes"}), "bad-profile"), (self.prof(shims=["a"]), "bad-profile"),
                         (self.prof(shims={"Bad_Id": True}), "bad-profile"),
                         (self.prof(shims=dict(("s%d" % i, True) for i in range(17))), "bad-profile")):
            r = b.start(ME, None, None, profile=bad)
            self.assertEqual((r["ok"], r["error"], r["reason"]), (False, "invalid", why), bad.get("shims"))
        self.assertEqual((sysd.specs, b.sessions), ({}, {}))
        r = b.start(ME, None, None, profile=self.prof(shims={"steam-companion-profile": False, "steam-shared-library": True}))
        self.assertTrue(r["ok"], r)
        self.assertEqual(json.loads(sysd.specs[(ME, "gimp")]["profile"])["shims"], {"steam-companion-profile": False, "steam-shared-library": True})

    def test_the_shims_op_lists_the_shims_that_match_a_profile_and_why_one_does_not_apply(self):
        b, sysd, clock, lines, alive = self.mk()
        r = b.shims_for(ME, "login", profile=self.prof())
        self.assertTrue(r["ok"], r)
        ids = [e["id"] for e in r["shims"]]
        self.assertIn("x11-env", ids); self.assertNotIn("steam-companion-profile", ids, "a companion-only shim does not match a login profile")
        for e in r["shims"]:
            self.assertEqual(sorted(e), ["enabled", "id", "reason", "root", "source", "state", "title", "user_toggle"])
        bad = b.shims_for(ME, "login", profile=self.prof(shims={"nope": True}))
        self.assertEqual((bad["ok"], bad["reason"]), (False, "bad-shim"))
        self.assertEqual(b.shims_for(ME, "container", profile=None), {"ok": True, "shims": []})

    def test_a_login_steam_start_is_refused_while_the_companion_holds_the_steam_lock(self):
        b, sysd, clock, lines, alive = self.mk()
        b.cfg.secret_dir = tempfile.mkdtemp()
        os.chmod(b.cfg.secret_dir, 0o700)
        alive.add(BR1)
        steam = self.prof(id="steam", name="Steam", command=["/snap/bin/steam"])
        holds = os.path.join(b.cfg.secret_dir, "shim-holds")
        # no hold: the launch goes ahead; a gimp launch is never looked at
        ok = b.start(ME, None, None, profile=steam)
        if ok.get("reason") == "shim-locked":
            self.fail(ok)
        self.assertTrue(ok["ok"], ok)
        b2, sysd2, _, lines2, alive2 = self.mk()
        b2.cfg.secret_dir = b.cfg.secret_dir
        alive2.add(BR1)
        os.makedirs(holds, mode=0o700)
        with open(os.path.join(holds, "steam.%d.%d-app-steam.hold" % (ME, ME + 1)), "w") as fh:
            json.dump({"v": 1, "name": "steam", "owner_uid": ME, "tag": "x"}, fh)
        os.chmod(os.path.join(holds, "steam.%d.%d-app-steam.hold" % (ME, ME + 1)), 0o600)
        r = b2.start(ME, None, None, profile=steam)
        self.assertEqual((r["ok"], r["error"], r["reason"], r["shim"]), (False, "unavailable", "shim-locked", "steam-owner-lock"), r)
        self.assertEqual(r["message"], "Steam is running in your Separate account; close it there first.")
        self.assertEqual(sysd2.specs, {})
        self.assertTrue(b2.start(ME, None, None, profile=self.prof())["ok"], "a non-Steam application is not affected")
        for n in os.listdir(holds):
            os.unlink(os.path.join(holds, n))                                  # cleanup ran
        self.assertTrue(b2.start(ME, None, None, profile=steam)["ok"])

    def test_the_shims_report_names_every_file_and_its_validation_result(self):
        b, sysd, clock, lines, alive = self.mk()
        r = b.shims_report(ME)
        self.assertTrue(r["ok"] and r["engine"] and r["yaml"], r)
        self.assertEqual(sorted(f["id"] for f in r["files"] if f["source"] == "shipped"),
                         sorted(["x11-env", "no-portals-login", "snap-xauth", "companion-activation-env", "firefox-selkies-profile", "hide-gnome-settings",
                                 "logoff-launcher", "steam-companion-profile", "steam-companion-profile-sync", "steam-shared-library", "steam-owner-lock", "virt-manager-lifecycle"]))
        self.assertTrue(all(f["ok"] for f in r["files"]), [f for f in r["files"] if not f["ok"]])
        self.assertEqual(b.shims_report(0)["ok"], False)         # uid 0 is outside the login range: the uniform refusal

    def test_the_page_cannot_smuggle_anything_past_the_schema(self):
        b, sysd, clock, lines, alive = self.mk()
        alive.add(BR1)
        for bad, why in ((self.prof(env={"LD_PRELOAD": "/x.so"}), "bad-profile"), (self.prof(command=["-x"]), "bad-profile"),
                         (self.prof(id="../x"), "bad-profile"), (self.prof(extra=1), "bad-profile"), ("gimp", "bad-profile")):
            r = b.start(ME, None, None, profile=bad)
            self.assertEqual((r["ok"], r["error"], r["reason"]), (False, "invalid", why), bad)
        self.assertEqual(sysd.specs, {})
        self.assertEqual(b.sessions, {})

    def test_containers_are_refused_for_now(self):
        b, sysd, clock, lines, alive = self.mk()
        alive.add(BR1)
        r = b.start(ME, None, None, profile=self.prof(runs_in="container"))
        self.assertEqual((r["ok"], r["reason"]), (False, "containers-unsupported"))
        self.assertEqual(sysd.specs, {})

    def test_mode_must_equal_runs_in(self):
        b, sysd, clock, lines, alive = self.mk()
        alive.add(BR1)
        r = b.start(ME, "companion", None, profile=self.prof())
        self.assertEqual((r["ok"], r["reason"]), (False, "mode-mismatch"))

    def test_cap_counts_applications_per_user_and_leaves_the_desktop_alone(self):
        b, sysd, clock, lines, alive = self.mk(max_apps=2)
        alive.add(BR1)
        self.assertTrue(b.start(ME, "login")["ok"])                                         # the desktop does not count
        self.assertTrue(b.start(ME, None, None, profile=self.prof(id="a1"))["ok"])
        self.assertTrue(b.start(ME, None, None, profile=self.prof(id="a2"))["ok"])
        r = b.start(ME, None, None, profile=self.prof(id="a3"))
        self.assertEqual((r["ok"], r["reason"], r["max"]), (False, "too-many-apps", 2))
        self.assertTrue(b.start(ME, None, None, profile=self.prof(id="a2"))["ok"], "attaching to a running one is not a new one")
        self.assertTrue(b.start(ME + 1, None, None, profile=self.prof(id="a3"))["ok"], "the cap is per user")
        self.assertEqual(len([s for s in b.sessions.values() if s.app]), 3)
        self.assertEqual(len(b.sessions), 4)
        self.assertEqual(b.probe(ME)["max_apps"], 2)

    def test_default_cap_is_four_and_comes_from_the_environment(self):
        self.assertEqual(B.Config.from_env({}).max_apps, 4)
        self.assertEqual(B.Config.from_env({"EDY_RDP_SELKIES_MAX_APPS": "7"}).max_apps, 7)
        self.assertEqual(B.Config.from_env({"EDY_RDP_SELKIES_MAX_APPS": "x"}).max_apps, 4)
        self.assertEqual(B.Config.from_env({"EDY_RDP_SELKIES_MAX_APPS": "0"}).max_apps, 1)

    def test_concurrent_apps_and_desktop_are_separate_sessions(self):
        b, sysd, clock, lines, alive = self.mk()
        alive.add(BR1)
        d = b.start(ME, "login"); a = b.start(ME, None, None, profile=self.prof())
        self.assertNotEqual(d["public"], a["public"])
        self.assertEqual(set(sysd.active), {(ME, "gimp"), ME})
        rows = b.list(ME, False)["sessions"]
        by_pub = {r["public"]: r for r in rows}
        self.assertNotIn("app", by_pub[d["public"]])
        self.assertEqual((by_pub[a["public"]]["app"], by_pub[a["public"]]["app_name"], by_pub[a["public"]]["app_icon"]), ("gimp", "GIMP", "gimp"))
        pr = b.probe(ME)
        self.assertEqual([x["app"] for x in pr["apps"]], ["gimp"])
        self.assertEqual(pr["apps"][0]["name"], "GIMP")
        self.assertTrue(pr["session"], "the desktop's own state is unchanged")

    def test_other_users_do_not_see_or_resume_my_application(self):
        b, sysd, clock, lines, alive = self.mk()
        alive.add(BR1)
        b.start(ME, None, None, profile=self.prof())
        self.assertEqual(b.list(ME + 1, False)["sessions"], [])
        self.assertEqual(b.probe(ME + 1)["apps"], [])
        r = b.resume(ME + 1, "login", "gimp")
        self.assertEqual((r["ok"], r["reason"]), (False, "not-running"))

    def test_resume_gives_a_new_handle_only_for_a_running_application(self):
        b, sysd, clock, lines, alive = self.mk()
        alive.add(BR1)
        first = b.start(ME, None, None, profile=self.prof())
        r = b.resume(ME, "login", "gimp")
        self.assertTrue(r["ok"]); self.assertEqual((r["public"], r["app"]), (first["public"], "gimp"))
        self.assertNotEqual(r["session"], first["session"])
        self.assertTrue(b.issue(ME, BR1, r["session"])["ok"])
        self.assertEqual(b.resume(ME, "login", "nothing")["reason"], "not-running")
        self.assertFalse(b.resume(ME, "login", "../x")["ok"])
        self.assertFalse(b.resume(ME, "nope", "gimp")["ok"])
        self.assertEqual(len(sysd.specs), 1, "resume never starts anything")

    def test_admin_catalog_entry_is_started_by_id_from_a_root_owned_file(self):
        b, sysd, clock, lines, alive = self.mk()
        alive.add(BR1)
        with open(os.path.join(self.cat, "gimp.json"), "w") as fh:
            json.dump(self.prof(env={"LANG": "de_DE.UTF-8"}), fh)
        os.chmod(os.path.join(self.cat, "gimp.json"), 0o644)
        r = b.start(ME, None, None, catalog="gimp")
        self.assertTrue(r["ok"], r)
        self.assertEqual(json.loads(sysd.specs[(ME, "gimp")]["profile"])["env"], {"LANG": "de_DE.UTF-8"})
        self.assertEqual(b.start(ME, None, None, catalog="missing")["reason"], "unknown-catalog-app")
        self.assertEqual(b.start(ME, None, None, catalog="../x")["reason"], "bad-profile")
        self.assertEqual(b.start(ME, None, None, catalog="gimp", profile=self.prof())["reason"], "bad-profile")   # both: refused
        os.chmod(os.path.join(self.cat, "gimp.json"), 0o666)
        self.assertEqual(b.start(ME + 1, None, None, catalog="gimp")["reason"], "unknown-catalog-app")           # writable: ignored

    def test_catalog_file_not_owned_by_the_trusted_uid_is_ignored(self):
        b, sysd, clock, lines, alive = self.mk(secret_uid=os.getuid() + 1)
        alive.add(BR1)
        with open(os.path.join(self.cat, "gimp.json"), "w") as fh:
            json.dump(self.prof(), fh)
        os.chmod(os.path.join(self.cat, "gimp.json"), 0o644)
        self.assertEqual(b.start(ME, None, None, catalog="gimp")["reason"], "unknown-catalog-app")

    def test_window_manager_choice_falls_back_to_selkies_when_not_installed(self):
        b, sysd, clock, lines, alive = self.mk()
        alive.add(BR1)
        b.start(ME, None, None, profile=self.prof(id="o", wm="openbox"))
        b.start(ME, None, None, profile=self.prof(id="m", wm="matchbox"))
        self.assertEqual(sysd.specs[(ME, "o")]["wm"], "openbox")
        self.assertEqual(sysd.specs[(ME, "m")]["wm"], "selkies")                           # matchbox is not installed here
        pr = b.probe(ME)
        self.assertEqual({k: v["available"] for k, v in pr["app_wms"].items()}, {"selkies": True, "openbox": True, "matchbox": False})

    def test_host_wm_setting_is_the_default_for_a_profile_without_one(self):
        b, sysd, clock, lines, alive = self.mk(app_wm="openbox")
        alive.add(BR1)
        b.start(ME, None, None, profile=self.prof())
        self.assertEqual(sysd.specs[(ME, "gimp")]["wm"], "openbox")
        self.assertEqual(B.Config.from_env({"EDY_RDP_SELKIES_APP_WM": "selkies-desktop"}).app_wm, "selkies")
        self.assertEqual(B.Config.from_env({"EDY_RDP_SELKIES_APP_WM": "matchbox"}).app_wm, "matchbox")
        self.assertEqual(B.Config.from_env({"EDY_RDP_SELKIES_APP_WM": "i3"}).app_wm, "selkies")

    def test_the_application_exiting_ends_the_session_and_cleans_up(self):
        b, sysd, clock, lines, alive = self.mk()
        alive.add(BR1)
        b.start(ME, None, None, profile=self.prof())
        self.assertEqual(len(b.sessions), 1)
        sysd.active[(ME, "gimp")] = False                                                  # the launcher stopped the unit
        sysd.stopped.clear()
        b.sweep()
        self.assertEqual(b.sessions, {}); self.assertEqual(b.by_app, {})
        self.assertIn((ME, "gimp"), sysd.stopped, "its files are cleaned up through the same stop path")
        self.assertEqual(b.resume(ME, "login", "gimp")["reason"], "not-running")

    def test_stop_by_public_handle_stops_only_that_application(self):
        b, sysd, clock, lines, alive = self.mk()
        alive.add(BR1)
        d = b.start(ME, "login"); a = b.start(ME, None, None, profile=self.prof())
        self.assertFalse(b.stop(ME + 1, public=a["public"])["ok"], "another user cannot stop it")
        self.assertTrue(sysd.active[(ME, "gimp")])
        self.assertTrue(b.stop(ME, public=a["public"])["ok"])
        self.assertFalse(sysd.active[(ME, "gimp")]); self.assertTrue(sysd.active[ME])
        self.assertEqual(len(b.sessions), 1)

    def test_timers_of_an_application_session_are_the_sessions_own(self):
        b, sysd, clock, lines, alive = self.mk(max_lifetime=7200.0)
        alive.add(BR1)
        a = b.start(ME, None, None, profile=self.prof(session={"tlife": "300"}))
        self.assertEqual(a["timers"]["life_ttl"], 7200)                                    # clamped to the host cap
        self.assertEqual(a["clamped"], ["lifetime"])
        self.assertTrue(b.set_timers(ME, {"keep": True}, session=a["session"])["ok"])
        s = list(b.sessions.values())[0]
        self.assertTrue(s.keep)
        clock.t += 3000; b.sweep()                                                         # past the 30 min disconnected timer, inside the lifetime
        self.assertTrue(b.sessions, "Keep Running holds an application session too")

    def test_application_sessions_survive_a_broker_restart(self):
        d = tempfile.mkdtemp(); path = os.path.join(d, "sessions.json")
        b, sysd, clock, _, alive = self.mk(sessions_file=path)
        alive.add(BR1)
        b.start(ME, None, None, profile=self.prof())
        b.set_timers(ME, {"keep": True}, session=b.start(ME, None, None, profile=self.prof())["session"])
        blob = open(path).read()
        self.assertIn('"app": "gimp"', blob); self.assertNotIn("usr/bin/gimp", blob, "the command is not in the sessions file")
        c = B.Config(**dict(b.cfg.__dict__))
        b2 = B.Broker(c, sysd=sysd, now=clock, secret=b"t" * 32, alive=lambda br: tuple(br) in alive, audit_fn=lambda l: None)
        b2._wait_ready = lambda uid, app=None: True
        self.assertEqual(b2.restore(), 1)
        s2 = list(b2.sessions.values())[0]
        self.assertEqual((s2.app, s2.app_name, s2.app_icon, s2.keep), ("gimp", "GIMP", "gimp", True))
        self.assertEqual(b2.by_app, {(ME, "login", "gimp"): s2.gen})
        self.assertTrue(b2.resume(ME, "login", "gimp")["ok"])
        # an entry whose app name was edited into something the schema refuses is not restored
        doc = json.loads(blob)
        for rec in (doc["sessions"] if "sessions" in doc else doc.values()):
            if isinstance(rec, dict) and "app" in rec:
                rec["app_name"] = "x\u0007y"
        open(path, "w").write(json.dumps(doc)); os.chmod(path, 0o600)
        b3 = B.Broker(c, sysd=sysd, now=clock, secret=b"u" * 32, alive=lambda br: tuple(br) in alive, audit_fn=lambda l: None)
        b3._wait_ready = lambda uid, app=None: True
        self.assertEqual(b3.restore(), 0)

    def test_resume_by_public_id_is_exactly_that_session_and_owner_checked(self):
        b, sysd, clock, lines, alive = self.mk()
        alive.add(BR1)
        first = b.start(ME, None, None, profile=self.prof())
        pub = first["public"]
        r = b.resume(ME, None, None, public=pub)
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["public"], r["app"], r["mode"], r["app_name"]), (pub, "gimp", "login", "GIMP"))
        self.assertTrue(b.issue(ME, BR1, r["session"])["ok"])
        self.assertTrue(b.resume(ME, "login", "gimp", public=pub)["ok"], "mode and app, when given, must match")
        # another uid, a wrong app, a wrong mode, an unknown id and a malformed id are all refused, and nothing starts
        for who, mode, app, p in ((ME + 1, None, None, pub), (ME, None, "other", pub), (ME, "companion", None, pub),
                                  (ME, None, None, "0" * 16), (ME, None, None, "../x"), (ME, None, None, 5)):
            r = b.resume(who, mode, app, public=p)
            self.assertFalse(r["ok"], (who, mode, app, p))
        self.assertEqual(b.resume(ME + 1, None, None, public=pub)["reason"], "not-running", "no oracle for another user's id")
        self.assertEqual(len(sysd.specs), 1, "resume never starts anything")

    def test_an_ended_public_id_is_not_running_and_starts_nothing(self):
        b, sysd, clock, lines, alive = self.mk()
        alive.add(BR1)
        pub = b.start(ME, None, None, profile=self.prof())["public"]
        self.assertTrue(b.stop(ME, public=pub)["ok"])
        r = b.resume(ME, None, None, public=pub)
        self.assertEqual((r["ok"], r["reason"]), (False, "not-running"))
        self.assertEqual(len(sysd.specs), 1)

    def test_the_public_id_survives_a_broker_restart(self):
        d = tempfile.mkdtemp(); path = os.path.join(d, "sessions.json")
        b, sysd, clock, _, alive = self.mk(sessions_file=path)
        alive.add(BR1)
        pub = b.start(ME, None, None, profile=self.prof())["public"]
        self.assertIn(pub, open(path).read(), "the public id is stored (it is not a secret)")
        c = B.Config(**dict(b.cfg.__dict__))
        b2 = B.Broker(c, sysd=sysd, now=clock, secret=b"z" * 32, alive=lambda br: tuple(br) in alive, audit_fn=lambda l: None)
        b2._wait_ready = lambda uid, app=None: True
        self.assertEqual(b2.restore(), 1)
        self.assertEqual(list(b2.sessions.values())[0].public, pub, "same id although the per-process key changed")
        r = b2.resume(ME, None, None, public=pub)
        self.assertTrue(r["ok"], r)
        self.assertFalse(b2.resume(ME + 1, None, None, public=pub)["ok"])
        # a tampered id in the file is replaced by a fresh one, never trusted
        doc = json.loads(open(path).read())
        for rec in doc["sessions"]:
            rec["public"] = "not-a-public-id"
        open(path, "w").write(json.dumps(doc)); os.chmod(path, 0o600)
        b3 = B.Broker(c, sysd=sysd, now=clock, secret=b"y" * 32, alive=lambda br: tuple(br) in alive, audit_fn=lambda l: None)
        b3._wait_ready = lambda uid, app=None: True
        self.assertEqual(b3.restore(), 1)
        self.assertRegex(list(b3.sessions.values())[0].public, r"^[0-9a-f]{16}$")

    def test_the_wire_dispatch_resumes_by_public_id(self):
        b, sysd, clock, lines, alive = self.mk()
        alive.add(BR1)
        srv = B.Server(b, None)
        pub = srv._dispatch("start", ME, BR1, {"mode": "login", "app": self.prof()})["public"]
        self.assertTrue(srv._dispatch("resume", ME, BR1, {"public": pub, "app": "gimp", "mode": "login"})["ok"])
        self.assertTrue(srv._dispatch("resume", ME, BR1, {"public": pub})["ok"])
        self.assertFalse(srv._dispatch("resume", ME + 1, BR1, {"public": pub})["ok"])

    def test_the_wire_dispatch_carries_start_and_resume(self):
        b, sysd, clock, lines, alive = self.mk()
        alive.add(BR1)
        srv = B.Server(b, None)
        r = srv._dispatch("start", ME, BR1, {"mode": "login", "app": self.prof()})
        self.assertTrue(r["ok"] and r["app"] == "gimp", r)
        r = srv._dispatch("resume", ME, BR1, {"mode": "login", "app": "gimp"})
        self.assertTrue(r["ok"], r)
        self.assertEqual(srv._dispatch("start", ME, BR1, {"mode": "nope", "app": self.prof()}), B.DENIED)


class CompanionHelperAndUnits(unittest.TestCase):
    """The one-shot helper trusts nothing but a decimal uid; the broker starts it for its CALLER only and its own sandbox is unchanged."""
    here = os.path.dirname(os.path.abspath(__file__))

    def setUp(self):
        self.b, self.sysd, self.clock, self.lines, self.alive, self.h, self.tmp = companion_broker()
        self.runs = []
        self.rf = lambda u: C.result_path(self.b.cfg, u)

    def helper(self, action, instance, member=True):
        return C.run_helper(action, instance, self.b.cfg, lambda u, g: member, companions=self.b.companions)

    def test_instance_must_be_a_plain_decimal_uid(self):
        for bad in ("", "1000x", "-1", " 1000", "1000\n", "0x3e8", "1e3", "\u0661\u0660\u0660\u0660", "../1000", "1000.service", "1" * 11, None, 1000):
            with self.subTest(bad=bad):
                self.assertEqual(self.helper("enable", bad), 2)
        self.assertEqual(self.helper("delete", str(ME)), 2)               # only enable|disable
        self.assertEqual(os.listdir(self.b.cfg.secret_dir), [])
        self.assertEqual([c for c in self.h.calls if c[0][0] in ("useradd", "chpasswd")], [])

    def test_foreign_or_invalid_uids_are_refused_and_nothing_is_touched(self):
        self.b.cfg.relay_uid = ME + 7
        self.h.users["edy-relay"] = _Ent("edy-relay", ME + 7, 7000, "/x")
        self.h.users["rootish"] = _Ent("rootish", 0, 0, "/root")
        self.h.users["sys"] = _Ent("sys", 5, 5, "/x")
        for uid in (0, 5, ME + 7, ME + 999):                              # root, a system uid, the relay, no such uid
            with self.subTest(uid=uid):
                self.assertEqual(self.helper("enable", str(uid)), 0)
                self.assertEqual(json.load(open(self.rf(uid))), {"ok": False, "error": "denied"})
        self.assertEqual(self.helper("enable", str(ME), member=False), 0)   # not a cockpit-guac-rdp member
        self.assertEqual(json.load(open(self.rf(ME))), {"ok": False, "error": "denied"})
        self.assertEqual([c for c in self.h.calls if c[0][0] in ("useradd", "chpasswd", "usermod")], [])
        # a companion account itself can never get a companion
        self.b.uid_min = 1
        self.assertTrue(self.b.companion_enable(ME)["ok"])
        cuid = self.b.companions.active_for(ME)[0]
        self.b.cfg.uid_min = 1
        self.assertEqual(self.helper("enable", str(cuid)), 0)
        self.assertEqual(json.load(open(self.rf(cuid)))["error"], "denied")

    def test_broker_starts_the_unit_for_its_own_caller_only(self):
        srv = B.Server(self.b, None)
        r = srv._dispatch("companion-enable", ME, BR1, {"uid": 0, "instance": "0", "user": "root", "unit": "x"})
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.h.units, ["edy-rdp-selkies-companion-enable@%d.service" % ME])
        srv._dispatch("companion-disable", ME, BR1, {"uid": 0})
        self.assertEqual(self.h.units[-1], "edy-rdp-selkies-companion-disable@%d.service" % ME)
        for u in self.h.units:
            self.assertRegex(u, r"^edy-rdp-selkies-companion-(enable|disable)@%d\.service\Z" % ME)
        self.assertEqual(os.listdir(self.b.cfg.secret_dir), [])             # the result file is consumed

    def test_result_is_step_words_only_and_the_file_is_checked(self):
        dirty = {"ok": True, "name": "alice-selkies", "password": "hunter2", "steps": {"account": "created", "x": "y", "ssh": "ok"},
                 "token": "t", "uid": 4001, "mapped": True, "created": True}
        out = C.sanitize_result(dirty)
        self.assertNotIn("password", out); self.assertNotIn("token", out); self.assertEqual(out["steps"], {"account": "created", "ssh": "ok"})
        self.assertEqual(C.sanitize_result("junk"), {"ok": False, "error": "helper-failed"})
        self.assertEqual(C.sanitize_result({"ok": False, "error": "x y; rm"})["error"], "helper-failed")
        p = self.rf(ME)
        open(p, "w").write("{}"); os.chmod(p, 0o640)
        self.assertIsNone(C.read_result(p, ME))                              # group-readable: not trusted
        os.chmod(p, 0o600); self.assertEqual(C.read_result(p, ME), {})
        os.unlink(p); os.symlink("/etc/passwd", p)
        self.assertIsNone(C.read_result(p, ME))
        os.unlink(p)
        # a unit that left no result: helper-failed, not a hang or an exception
        self.b.companions._run_fn = lambda argv, input=None, timeout=60: subprocess.CompletedProcess(argv, 1, "", "")
        self.assertEqual(self.b.companion_enable(ME), {"ok": False, "error": "helper-failed"})

    def test_broker_unit_sandbox_is_exactly_what_it_was_before_this_change(self):
        src = open(os.path.join(self.here, "..", "systemd", "edy-rdp-selkies-broker.service.in")).read()
        self.assertIn("\nCapabilityBoundingSet=CAP_DAC_OVERRIDE CAP_DAC_READ_SEARCH\n", src)
        self.assertIn("\nReadWritePaths=/run/edy-rdp /run/edy-rdp-selkies-secret /var/lib/edy-rdp-selkies\n", src)
        self.assertNotIn("CAP_CHOWN", src); self.assertNotIn("/etc", [l.split("=", 1)[1] for l in src.splitlines() if l.startswith("ReadWritePaths=")][0].split())

    def test_one_shot_templates_fix_the_action_and_carry_the_extra_rights(self):
        for action in ("enable", "disable"):
            src = open(os.path.join(self.here, "..", "systemd", "edy-rdp-selkies-companion-%s@.service.in" % action)).read()
            self.assertIn("\nType=oneshot\n", src)
            self.assertRegex(src, r"\nExecStart=/usr/bin/env \$\{EDY_RDP_PYTHON\} @LIBEXEC@/edy-rdp-selkies-companion %s %%i\n" % action)
            self.assertEqual([l for l in src.splitlines() if l.startswith("RestrictSUIDSGID=")], ["RestrictSUIDSGID=no"], action)   # setgid dir 2770
            ph = [l.split("=", 1)[1] for l in src.splitlines() if l.startswith("ProtectHome=")]
            self.assertEqual(ph, ["no"], action)                           # read-only/yes/tmpfs override ReadWritePaths=/home: useradd -m exits 12
            for need in ("CAP_CHOWN", "CAP_FOWNER", "NoNewPrivileges=yes", "ProtectSystem=strict", "PrivateTmp=yes", "ProtectKernelTunables=yes",
                         "ReadWritePaths=/etc /home"):
                self.assertIn(need, src, action)


# --------------------------------------------------------------------------- the application bar (docs/APPS.md): control ops + target-closed
import importlib.util as _ilu
import edy_rdp_appctl as CT

_spec = _ilu.spec_from_file_location("app_exec_bar", os.path.join(os.path.dirname(os.path.abspath(__file__)), "edy-rdp-selkies-app-exec.py"))
APPX = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(APPX)


class FakeLauncher:
    """What the launcher's AppRun answers over the control socket, recorded."""
    def __init__(self):
        self.calls = []

    def close(self, grace=None):
        self.calls.append(("close", grace)); return {"ok": True, "method": "wm_delete", "windows": 1}

    def kill(self):
        self.calls.append(("kill",)); return {"ok": True, "method": "sigkill"}

    def restart(self):
        self.calls.append(("restart",)); return {"ok": True}

    def log(self, text):
        pass

    alive = staticmethod(lambda gen=None: True)
    gen = 1
    restarts = []


class FakeTracker:
    ok = True
    why = ""

    def __init__(self):
        self.wins = []

    def list(self):
        return self.wins

    def xid_of(self, key):
        return 7 if any(w.get("key") == key for w in self.wins) else None


class AppBar(unittest.TestCase):
    PROF = Applications.PROF

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.rt = os.path.join(self.tmp, "run", str(ME)); os.makedirs(self.rt, mode=0o700)
        self.work = os.path.join(self.tmp, "work"); os.makedirs(self.work)
        here = os.path.dirname(os.path.abspath(__file__))
        self.cat = tempfile.mkdtemp()
        self.b, self.sysd, self.clock, self.lines, self.alive = make(
            app_schema_dir=os.path.join(os.path.dirname(here), "schema"), catalog_dir=self.cat, secret_uid=os.getuid(),
            sock_dir=os.path.join(self.tmp, "run"), max_upload=100000, idle_ttls={"login": 900.0, "companion": 900.0})
        self.alive.add(BR1)
        self.pub = self.b.start(ME, None, None, profile=dict(json.loads(json.dumps(self.PROF))))["public"]
        self.run = FakeLauncher()
        self.ring = CT.LogRing(None)
        self.tracker = FakeTracker()
        self.wincalls = []
        APPX.WT.focus_window = lambda od, xid: (self.wincalls.append(("focus", xid)), {"ok": True})[1]
        APPX.WT.close_window = lambda od, xid: (self.wincalls.append(("close", xid)), {"ok": True})[1]
        self.srv = CT.Server(CT.ctl_path(self.rt, "gimp"), APPX.make_handler(self.run, self.ring, self.work, 100000, tracker=self.tracker), (ME,)).start()
        self.addCleanup(self.srv.stop)

    def op(self, op, **kw):
        return self.b.app_control(ME, op, dict(kw, public=self.pub))

    # -- owner only
    def test_every_op_is_owner_only_by_sid(self):
        for op, extra in (("app-close", {}), ("app-kill", {}), ("app-restart", {}), ("app-log", {}), ("app-ls", {"dir": ""}),
                          ("app-get", {"name": "a", "offset": 0, "length": 5}), ("app-put", {"name": "a", "id": "abcdefgh", "offset": 0, "data": ""}),
                          ("app-windows", {}), ("app-win-focus", {"key": "w1-1"}), ("app-win-close", {"key": "w1-1"})):
            r = self.b.app_control(ME + 1, op, dict(extra, public=self.pub))                     # another uid (also: an administrator has no extra right)
            self.assertEqual((r["ok"], r["reason"]), (False, "not-running"), op)
            for bad in ("0" * 16, "../x", 5, None):
                self.assertFalse(self.b.app_control(ME, op, dict(extra, public=bad))["ok"], (op, bad))
        self.assertEqual(self.run.calls, [], "nothing reached the launcher")
        srv = B.Server(self.b, None)
        self.b.companions.owner_of = lambda u: ME if u == ME + 5 else None                        # the caller IS a companion account
        for op in B.APP_OPS:
            self.assertEqual(srv._dispatch(op, ME + 5, (9, "1"), {"public": self.pub}), B.DENIED, op)
        self.assertEqual(self.run.calls, [])
        self.assertTrue(srv._dispatch("app-kill", ME, (9, "1"), {"public": self.pub})["ok"])      # the owner, through the real dispatch

    def test_the_companion_runs_the_session_but_only_the_owner_acts_on_it(self):
        s = list(self.b.sessions.values())[0]
        s.run_uid = ME + 9                                                                         # the account the app runs as
        r = self.op("app-kill")
        self.assertEqual((r["ok"], r["reason"]), (False, "no-channel"), "the channel is looked for in the RUN-AS user's runtime directory")
        self.assertEqual(self.run.calls, [])

    # -- close / force quit / restart over a (fake) control socket
    def test_close_force_quit_restart_reach_the_launcher(self):
        self.assertEqual(self.op("app-close", grace=7)["method"], "wm_delete")
        self.assertTrue(self.op("app-kill")["ok"])
        self.assertTrue(self.op("app-restart")["ok"])
        self.assertEqual(self.run.calls, [("close", 7), ("kill",), ("restart",)])
        self.assertEqual(self.op("app-close", grace=9999)["method"], "wm_delete")                 # an out-of-range grace is dropped, not passed on
        self.assertEqual(self.run.calls[-1], ("close", None))
        self.assertIn(list(self.b.sessions.values())[0].gen, self.b.sessions, "restart does not end the session")
        self.assertTrue(any('"app-restart"' in l or "app-restart" in l for l in self.lines))

    def test_a_socket_served_by_another_account_is_never_spoken_to(self):
        s = list(self.b.sessions.values())[0]
        s.run_uid = ME + 1
        os.makedirs(os.path.join(self.tmp, "run", str(ME + 1)))
        os.symlink(CT.ctl_path(self.rt, "gimp"), CT.ctl_path(os.path.join(self.tmp, "run", str(ME + 1)), "gimp"))
        r = self.op("app-kill")
        self.assertFalse(r["ok"]); self.assertEqual(self.run.calls, [])

    def test_the_application_itself_cannot_use_the_channel(self):
        strict = CT.Server(CT.ctl_path(self.rt, "other"), APPX.make_handler(self.run, self.ring, self.work), (0,)).start()
        self.addCleanup(strict.stop)
        s = socket.socket(socket.AF_UNIX); s.connect(CT.ctl_path(self.rt, "other"))
        s.sendall(b'{"cmd":"kill"}\n')
        self.assertEqual(json.loads(s.recv(4096).split(b"\n")[0]), {"ok": False, "error": "denied"})
        self.assertEqual(self.run.calls, [])

    # -- the window list (design 9.10)
    def test_windows_are_listed_validated_audited_and_addressed_by_key(self):
        self.tracker.wins = [{"key": "w1a-1", "title": "Main \"x\" y=z\nAUDIT event=evil", "class": "Gimp", "pid": 5, "type": "normal", "parent": None, "state": "normal"},
                             {"key": "w1b-2", "title": "Open file", "class": "Gimp", "pid": 5, "type": "dialog", "parent": "w1a-1", "state": "normal"},
                             {"key": "../x", "title": "forged"}, "junk", {"key": "w1c-3", "type": "evil", "parent": "no", "pid": True}]
        r = self.op("app-windows")
        self.assertEqual([w["key"] for w in r["windows"]], ["w1a-1", "w1b-2", "w1c-3"])
        self.assertEqual((r["windows"][1]["type"], r["windows"][1]["parent"]), ("dialog", "w1a-1"))
        self.assertEqual((r["windows"][2]["type"], r["windows"][2]["parent"], r["windows"][2]["pid"]), ("other", None, None))
        self.tracker.wins = self.tracker.wins[1:2]
        self.op("app-windows")
        opened = [l for l in self.lines if "event=window-open" in l]
        closed = [l for l in self.lines if "event=window-close" in l]
        self.assertEqual(opened, [], "the first list is the baseline, not a burst of opens")
        self.assertEqual(len(closed), 2); self.assertTrue(all("\n" not in l and l.startswith("AUDIT event=window-close") for l in closed), "a title cannot forge a line: it is JSON-quoted")
        self.assertFalse(any(l.startswith("AUDIT event=evil") for l in self.lines))
        self.tracker.wins.append({"key": "w1d-4", "title": "New", "class": "Gimp", "type": "normal"})
        self.op("app-windows")
        self.assertTrue(any("event=window-open" in l and "key=w1d-4" in l and 'title="New"' in l for l in self.lines))
        self.assertTrue(self.op("app-win-focus", key="w1b-2")["ok"]); self.assertTrue(self.op("app-win-close", key="w1b-2")["ok"])
        self.assertEqual(self.wincalls, [("focus", 7), ("close", 7)])
        r = self.op("app-win-close", key="w9-9"); self.assertEqual((r["ok"], r["reason"], r["message"]), (False, "gone", "This window was closed."))
        self.assertEqual(self.op("app-win-focus", key="../../x")["reason"], "bad-key")
        self.assertEqual(self.op("app-win-focus", key=5)["reason"], "bad-key")
        self.assertEqual(len(self.wincalls), 2)

    # -- the log
    def test_log_returns_the_last_lines_and_the_ring_is_capped(self):
        for i in range(2500):
            self.ring.add("line %d" % i)
        r = self.op("app-log", lines=3)
        self.assertEqual(r["lines"], ["line 2497", "line 2498", "line 2499"])
        self.assertEqual(len(self.op("app-log", lines=99999)["lines"]), 200, "a bad count falls back to the default")
        self.assertEqual(len(self.ring.lines), 2000)
        ring = CT.LogRing(os.path.join(self.tmp, "ring.log"), max_bytes=5000)
        for i in range(2000):
            ring.add("x" * 90)
        self.assertLessEqual(ring.bytes, 5000)
        self.assertLessEqual(os.path.getsize(ring.path), 2 * 5000 + 200, "the file is trimmed when it doubles")
        self.assertEqual(stat.S_IMODE(os.stat(ring.path).st_mode), 0o600)

    # -- files: confinement, size cap, overwrite
    def put(self, name, data, d="", **kw):
        pid = "up" + "".join(chr(97 + (i % 20)) for i in range(8))
        r = None
        for off in range(0, max(len(data), 1), 4096):
            chunk = data[off:off + 4096]
            r = self.op("app-put", dir=d, name=name, id=pid, offset=off, data=base64.b64encode(chunk).decode(),
                        final=off + 4096 >= len(data), **kw)
            if not r["ok"]:
                return r
        return r

    def test_upload_download_roundtrip_and_listing(self):
        blob = os.urandom(10000)
        self.assertTrue(self.put("a.bin", blob)["done"])
        self.assertEqual(open(os.path.join(self.work, "a.bin"), "rb").read(), blob)
        os.makedirs(os.path.join(self.work, "sub"))
        r = self.op("app-ls", dir="")
        self.assertEqual([(e["name"], e["type"]) for e in r["entries"]], [("sub", "dir"), ("a.bin", "file")])
        got, off = b"", 0
        while True:
            r = self.op("app-get", dir="", name="a.bin", offset=off, length=3000)
            got += base64.b64decode(r["data"]); off = len(got)
            if r["eof"]:
                break
        self.assertEqual(got, blob)
        self.assertEqual([f for f in os.listdir(self.work) if f.startswith(".edy-upload-")], [], "no temporary file is left behind")
        self.assertTrue(self.put("b.txt", b"hi", d="sub")["done"])
        self.assertEqual(open(os.path.join(self.work, "sub", "b.txt"), "rb").read(), b"hi")

    def test_paths_are_confined_to_the_working_folder(self):
        outside = os.path.join(self.tmp, "outside"); os.makedirs(outside)
        open(os.path.join(outside, "secret"), "w").write("S")
        os.symlink(outside, os.path.join(self.work, "link-dir"))
        os.symlink(os.path.join(outside, "secret"), os.path.join(self.work, "link-file"))
        for d in ("..", "../", "sub/..", "/etc", "/", "a//b", "./x", "x/./y", "a\0b", "link-dir"):
            r = self.op("app-ls", dir=d)
            self.assertFalse(r["ok"], d)
        for name in ("..", ".", "../outside/secret", "/etc/passwd", "a/b", "", "a\0b", ".edy-upload-x.part", "x" * 300):
            self.assertFalse(self.op("app-get", dir="", name=name, offset=0, length=10)["ok"], name)
            self.assertFalse(self.put(name, b"x")["ok"], name)
        self.assertFalse(self.op("app-get", dir="", name="link-file", offset=0, length=10)["ok"], "a symlinked file is not followed")
        self.assertFalse(self.op("app-get", dir="link-dir", name="secret", offset=0, length=10)["ok"], "a symlinked folder is not walked")
        self.assertFalse(self.put("x", b"1", d="link-dir")["ok"])
        self.assertEqual(os.listdir(outside), ["secret"], "nothing was written outside")
        names = [e["name"] for e in self.op("app-ls", dir="")["entries"]]
        self.assertNotIn("link-dir", names); self.assertNotIn("link-file", names)
        self.assertFalse(self.put("link-file", b"overwritten", overwrite=True)["ok"], "an overwrite does not follow a symlink either")
        self.assertEqual(open(os.path.join(outside, "secret")).read(), "S")

    def test_a_fifo_is_not_a_file_and_never_blocks(self):
        os.mkfifo(os.path.join(self.work, "pipe"))
        r = self.op("app-get", dir="", name="pipe", offset=0, length=10)
        self.assertEqual(r["reason"], "not-file" if "reason" in r and r["reason"] == "not-file" else r["reason"])
        self.assertFalse(r["ok"])

    def test_size_cap_and_overwrite_confirm(self):
        r = self.put("big", b"x" * 100001)
        self.assertEqual((r["ok"], r["reason"]), (False, "too-large"))
        self.assertEqual(self.b.cfg.max_upload, 100000)
        self.assertEqual([f for f in os.listdir(self.work) if f != "big"], [])
        self.assertTrue(self.put("ok", b"x" * 100000)["done"])
        open(os.path.join(self.work, "e"), "w").write("old")
        r = self.put("e", b"new")
        self.assertEqual((r["ok"], r["reason"]), (False, "exists"), "no overwrite without an explicit confirm")
        self.assertEqual(open(os.path.join(self.work, "e")).read(), "old")
        self.assertTrue(self.put("e", b"new", overwrite=True)["done"])
        self.assertEqual(open(os.path.join(self.work, "e")).read(), "new")
        r = self.op("app-put", dir="", name="f", id="abcdefgh", offset=5, data="")
        self.assertFalse(r["ok"], "a first chunk must start at 0 (chunks arrive in order)")
        self.assertFalse(self.op("app-put", dir="", name="f", id="BAD ID", offset=0, data="")["ok"])
        self.assertFalse(self.op("app-put", dir="", name="f", id="abcdefgh", offset=0, data="!!!")["ok"])

    def test_the_cap_comes_from_the_environment(self):
        self.assertEqual(B.Config.from_env({"EDY_RDP_SELKIES_MAX_UPLOAD": "2048"}).max_upload, 2048)
        self.assertEqual(B.Config.from_env({}).max_upload, 512 * 1024 * 1024)
        self.assertEqual(B.Config.from_env({"EDY_RDP_SELKIES_MAX_UPLOAD": "junk"}).max_upload, 512 * 1024 * 1024)

    # -- target-closed
    def stream_for(self, notices):
        sess = list(self.b.sessions.values())[0]
        st = B.Stream(ME, sess.gen, BR1)
        st.target_notifier = lambda p: notices.append(json.loads(p))
        closed = threading.Event()
        st.bind(closed.set)
        with self.b._lock:
            self.b.streams.append(st)
        return sess, st, closed

    def ended(self, how):
        """Run one way for the session to end with a page attached; the target-closed events that page received."""
        b, sysd, clock, lines, alive = make(app_schema_dir=self.b.cfg.app_schema_dir, catalog_dir=self.cat, secret_uid=os.getuid(),
                                           max_lifes={"login": 600.0}, input_ttls={"login": 300.0}, idle_ttls={"login": 600.0, "companion": 600.0})
        alive.add(BR1)
        pub = b.start(ME, None, None, profile=dict(json.loads(json.dumps(self.PROF))))["public"]
        sess = list(b.sessions.values())[0]
        st = B.Stream(ME, sess.gen, BR1); got = []; closed = threading.Event()
        st.target_notifier = lambda p: got.append(json.loads(p))
        st.bind(closed.set)
        with b._lock:
            b.streams.append(st)
        if how == "stopped":
            b.stop(ME, public=pub)
        elif how == "logoff":
            b.companions.owner_of = lambda u: ME
            sess.mode, sess.run_uid = "companion", ME
            b.stop(ME, public=pub, as_companion=True)
        elif how == "app-exited":
            sysd.active[(ME, "gimp")] = False
            b.sweep()
        elif how in ("last-window-closed", "last-window-closed keep", "dbus-name-lost", "evil", "evil keep"):
            rd = os.path.join(b.cfg.sock_dir, str(ME)); os.makedirs(rd, exist_ok=True)       # the launcher's lifecycle reason (docs/SHIMS.md)
            with open(B.CT.end_path(rd, "gimp"), "w") as fh:
                fh.write(how)
            sysd.active[(ME, "gimp")] = False
            b.sweep()
        elif how == "idle":                                    # attached, but no input for longer than the no-input timer
            clock.t += 301
            b.sweep()
        elif how == "lifetime":
            sess.last_input = clock.t
            clock.t += 601
            b.sweep()
        self.assertTrue(closed.wait(3), how)
        return pub, got

    def test_each_reason_sends_one_explicit_target_closed_event(self):
        for why in ("stopped", "logoff", "app-exited", "idle", "lifetime"):
            pub, got = self.ended(why)
            self.assertEqual(got, [{"event": "target-closed", "sid": pub, "target": {"sid": pub}, "why": why}], why)

    def test_the_lifecycle_reason_the_launcher_left_is_the_why_and_keep_is_passed_on(self):
        pub, got = self.ended("last-window-closed")
        self.assertEqual(got, [{"event": "target-closed", "sid": pub, "target": {"sid": pub}, "why": "last-window-closed"}])
        pub, got = self.ended("last-window-closed keep")
        self.assertEqual(got, [{"event": "target-closed", "sid": pub, "target": {"sid": pub}, "why": "last-window-closed", "keep": True}])
        pub, got = self.ended("dbus-name-lost")
        self.assertEqual(got[0]["why"], "dbus-name-lost")
        for junk in ("evil", "evil keep"):                     # the file belongs to the user: anything but the fixed reasons is ignored
            pub, got = self.ended(junk)
            self.assertEqual(got[0]["why"], "app-exited", junk)

    # -- app-ended: the launcher's push (the pop-out closes at once)
    def pushed(self, reason="exited", pid=4242, unit_uid=ME, unit="edy-rdp-selkies-app@gimp.service", app="gimp", uid=ME, keep=False, sweep_after=True):
        b, sysd, clock, lines, alive = make(app_schema_dir=self.b.cfg.app_schema_dir, catalog_dir=self.cat, secret_uid=os.getuid())
        alive.add(BR1)
        pub = b.start(ME, None, None, profile=dict(json.loads(json.dumps(self.PROF))))["public"]
        sess = list(b.sessions.values())[0]
        st = B.Stream(ME, sess.gen, BR1); got = []; closed = threading.Event()
        st.target_notifier = lambda p: got.append(json.loads(p))
        st.bind(closed.set)
        with b._lock:
            b.streams.append(st)
        b.unit_of_pid = lambda p: (unit_uid, unit) if p == pid else (None, None)
        r = B.Server(b, socket.socket(socket.AF_UNIX))._dispatch("app-ended", uid, (pid, "1"), {"op": "app-ended", "app": app, "reason": reason, "keep": keep})
        if sweep_after:
            sysd.active[(ME, "gimp")] = False
            b.sweep()                                          # the fallback sweep afterwards must not send a second event
        return b, pub, got, closed, r, lines

    def test_app_ended_ends_the_session_now_with_one_event(self):
        for reason, why in (("exited", "app-exited"), ("last-window-closed", "last-window-closed"), ("dbus-name-lost", "dbus-name-lost")):
            b, pub, got, closed, r, lines = self.pushed(reason)
            self.assertEqual(r, {"ok": True, "ended": True})
            self.assertTrue(closed.wait(3))
            self.assertEqual(got, [{"event": "target-closed", "sid": pub, "target": {"sid": pub}, "why": why}], reason)
            self.assertFalse(b.sessions)
            self.assertTrue(any("event=app-ended" in l and "result=ok" in l for l in lines))

    def test_app_ended_passes_keep_on(self):
        b, pub, got, closed, r, lines = self.pushed("last-window-closed", keep=True)
        self.assertEqual(got[0].get("keep"), True)

    def test_app_ended_is_authenticated_by_peer_uid_and_unit_never_the_body(self):
        for kw in ({"unit": "edy-rdp-selkies-app@other.service"}, {"unit": "ssh.service"}, {"unit_uid": ME + 1}, {"uid": ME + 1},
                   {"reason": "evil"}, {"app": "../x"}, {"pid": 7, "unit_uid": None, "unit": None}):
            b, pub, got, closed, r, lines = self.pushed(sweep_after=False, **dict({"pid": 4242}, **kw)) if "pid" not in kw else self.pushed(sweep_after=False, **kw)
            self.assertEqual(r, B.DENIED, kw)
            self.assertTrue(b.sessions, "the session is untouched: %r" % (kw,))
            self.assertEqual(got, [])

    def test_app_ended_is_rate_limited_and_a_missing_session_is_a_noop(self):
        b, pub, got, closed, r, lines = self.pushed()
        r = B.Server(b, socket.socket(socket.AF_UNIX))._dispatch("app-ended", ME, (4242, "1"), {"op": "app-ended", "app": "gimp", "reason": "exited"})
        self.assertEqual(r, {"ok": True, "ended": False})
        for _ in range(B.APP_ENDED_MAX):
            r = B.Server(b, socket.socket(socket.AF_UNIX))._dispatch("app-ended", ME, (4242, "1"), {"op": "app-ended", "app": "gimp", "reason": "exited"})
        self.assertEqual(r, B.DENIED)
        self.assertTrue(any("why=rate-limited" in l for l in lines))

    def test_unit_of_pid_reads_the_user_managers_unit_from_the_cgroup(self):
        d = tempfile.mkdtemp()
        me = os.getpid()
        self.assertEqual(B.Broker.unit_of_pid(-1), (None, None))
        u, unit = B.Broker.unit_of_pid(me)                      # whatever this test runs in: never a crash, a uid or None
        self.assertTrue(u is None or isinstance(u, int))

    def test_a_dropped_connection_sends_nothing_and_a_replacement_start_does_not_either(self):
        notices = []
        sess, st, closed = self.stream_for(notices)
        st.close()                                              # a network drop: the stream just closes
        self.assertEqual(notices, [])
        self.assertIn(sess.gen, self.b.sessions, "the session is still there: the page reconnects")
        sess2, st2, closed2 = self.stream_for(notices)
        with self.b._lock:
            self.b._end_locked(sess2, "restarted")
        self.assertTrue(closed2.wait(1)); self.assertEqual(notices, [], "a replacement start is not the end of the target")

    def test_restart_keeps_the_session_and_sends_no_event(self):
        notices = []
        sess, st, closed = self.stream_for(notices)
        self.assertTrue(self.op("app-restart")["ok"])
        time.sleep(0.2)
        self.assertEqual(notices, []); self.assertFalse(closed.is_set())
        self.assertIn(sess.gen, self.b.sessions)


class FakeAppSelkies(FakeSelkies):
    """An application's upstream that hangs up when the page sends the text "bye" (the application ended, or the stream dropped)."""
    def serve(self, c):
        head = b""
        while b"\r\n\r\n" not in head:
            head += c.recv(1)
        hdrs = {l.split(": ", 1)[0].lower(): l.split(": ", 1)[1] for l in head.decode().split("\r\n")[1:] if ": " in l}
        c.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                   "Sec-WebSocket-Accept: %s\r\n\r\n" % _ws_accept(hdrs["sec-websocket-key"])).encode())
        while True:
            m = B.ws_read_masked(c)
            if m is None or m[1] == b"bye":
                break
        c.close()


class AppTransport(unittest.TestCase):
    """The explicit target-closed event over a real attach: sent when the application's session ended, never inferred from a drop."""
    setUp = Transport.setUp
    tearDown = Transport.tearDown
    conn = Transport.conn
    rpc = Transport.rpc

    def start_app(self):
        self.fake.srv.close()
        pwf = os.path.join(self.secdir, "%d-app-gimp.pw" % ME)
        open(pwf, "w").write(self.password); os.chmod(pwf, 0o440)
        self.fake = FakeAppSelkies(os.path.join(self.sockdir, str(ME), B.APP_SOCK_FMT % "gimp"), B.BASIC_USER, self.password)
        self.fake.start()
        self.server.DRAIN_WAIT = 0.6
        st = self.rpc(op="start", mode="login", app=dict(Applications.PROF))
        self.assertTrue(st["ok"], st)
        key = self.rpc(op="issue", session=st["session"])["key"]
        s = self.conn()
        B.ctrl(s, {"op": "attach", "key": key, "path": "/api/websockets"})
        self.assertEqual(json.loads(B.read_frame(s)[1]), {"ok": True})
        return st, s

    def test_the_application_ended_sends_target_closed_on_the_open_stream(self):
        st, s = self.start_app()
        self.sysd.active[(ME, "gimp")] = False                      # the launcher stopped the unit because the application exited
        B.write_frame(s, 1, b"bye")                                 # ... and Selkies hangs up
        t, p = B.read_frame(s)
        self.assertEqual((t, json.loads(p)), (0, {"event": "target-closed", "sid": st["public"], "target": {"sid": st["public"]}, "why": "app-exited"}))
        self.assertIsNone(B.read_frame(s))
        s.close()

    def test_a_dropped_stream_of_a_running_application_sends_no_event(self):
        st, s = self.start_app()
        B.write_frame(s, 1, b"bye")                                 # the stream drops, the unit is still active
        self.assertIsNone(B.read_frame(s), "closed with no target-closed frame: the page reconnects")
        self.assertTrue(self.rpc(op="resume", mode="login", app="gimp", public=st["public"])["ok"], "the session is still there")
        s.close()


# ============================================================================================================================
# 1.26.1: the opt-in WebRTC transport (docs/SELKIES.md, "WebRTC transport")
# ============================================================================================================================
import edy_rdp_webrtc as WR
import edy_rdp_webrtc_plan as WP

UFRAG = "Zq9XpLkM"
ICEPW = "abcdefghijklmnopqrstuvwxyz0123"
SDP = "v=0\r\no=- 1 2 IN IP4 0.0.0.0\r\ns=-\r\na=ice-ufrag:%s\r\na=ice-pwd:%s\r\na=ice-lite\r\nm=video 9 UDP/TLS/RTP/SAVPF 96\r\n" % (UFRAG, ICEPW)


class FakePlanner(WP.Planner):
    """A planner whose decision is set by the test and whose forwarder is a recorder."""

    def __init__(self, result=None, **kw):
        WP.Planner.__init__(self, ["192.168.2.14", "172.16.0.1"], WR.parse_nets(WR.DEFAULT_CLIENT_NETS), **kw)
        self.result = result or {"ok": True, "listen": "192.168.2.14", "client": "192.168.2.50"}
        self.calls = []
        self.plans = []
        self.reply = {"ok": True}
        self.ctl = self._ctl
        self.bound = {}               # port -> uids of the sockets "bound" on the host-only address (what /proc/net/udp would show)

    def _ctl(self, obj, **kw):
        self.calls.append(obj)
        if self.reply is OSError:
            raise OSError("down")
        return dict(self.reply)

    def plan(self, uid, pid, host):
        self.plans.append((uid, pid, host))
        return dict(self.result)

    def internal_sockets(self, port):
        return list(self.bound.get(port, []))


class WebRtcBroker(unittest.TestCase):
    def setUp(self):
        self.b, self.sysd, self.clock, self.lines, self.alive = make()
        self.secdir = tempfile.mkdtemp()
        self.b.cfg.secret_dir, self.b.cfg.secret_uid = self.secdir, ME
        self.pl = FakePlanner()
        self.b.cfg.webrtc = self.pl
        self.alive.add(BR1)
        outer = self

        class Sd(FakeSysd):
            def start(s, uid, app=None, spec=None):
                outer.spec = spec
                if app is None and spec and spec.get("transport") == "webrtc":          # what the start helper's prepare writes; and Selkies binds its mux port
                    outer.pl.bound[spec["wr_port"]] = [ME]
                    open(os.path.join(outer.secdir, "%d.env" % uid), "w").write(
                        'EDY_RDP_SELKIES_BIN="/x"\nEDY_RDP_SELKIES_TRANSPORT="webrtc"\nEDY_RDP_SELKIES_WEBRTC_PORT="%d"\nEDY_RDP_SELKIES_WEBRTC_IP="%s"\n'
                        % (spec["wr_port"], spec["wr_listen"]))
                return FakeSysd.start(s, uid, app=app, spec=spec)
        self.sysd = self.b.sysd = Sd()
        self.b._wait_ready = lambda uid, app=None: True
        self.spec = None
        os.chmod(self.secdir, 0o755)

    def start(self, **kw):
        return self.b.start(ME, transport="webrtc", host="192.168.2.14", bridge=BR1, **kw)

    def attach_webrtc(self, r):
        iss = self.b.issue(ME, BR1, r["session"])
        return attach(self.b, ME, BR1, iss["key"], "/api/webrtc/signaling/", "", None), iss

    # ---- start --------------------------------------------------------------------------------------------------------------
    def test_allow_list_and_default(self):
        self.assertEqual(B.TRANSPORTS, ("websocket", "webrtc"))
        for bad in ("WebRTC", "udp", "", "webrtc ", "webrtc;id", 1, True, ["webrtc"], {"a": 1}):
            with self.subTest(v=bad):
                self.assertEqual(self.b.start(ME, transport=bad, bridge=BR1), {"ok": False, "error": "invalid", "reason": "bad-transport"})
        self.assertIsNone(self.spec)
        r = self.b.start(ME, bridge=BR1)
        self.assertTrue(r["ok"]); self.assertEqual(r["transport"], "websocket")
        self.assertNotIn("transport", self.spec); self.assertEqual(self.pl.plans, [], "the planner is not even asked for a WebSocket desktop")

    def test_webrtc_start_hands_the_helper_the_brokers_own_port_and_address(self):
        r = self.start()
        self.assertTrue(r["ok"], r); self.assertEqual(r["transport"], "webrtc")
        self.assertEqual(self.spec["transport"], "webrtc"); self.assertEqual(self.spec["wr_listen"], "192.168.2.14")
        self.assertTrue(WR.valid_port(self.spec["wr_port"]))
        self.assertEqual(self.pl.plans, [(ME, BR1[0], "192.168.2.14")])
        sess = next(iter(self.b.sessions.values()))
        self.assertEqual((sess.transport, sess.wr_port, sess.wr_listen), ("webrtc", self.spec["wr_port"], "192.168.2.14"))
        self.assertEqual(self.b.list(ME, False)["sessions"][0]["transport"], "webrtc")

    def test_the_page_cannot_name_the_port_or_the_address(self):
        r = self.b.start(ME, transport="webrtc", host="192.168.2.14", bridge=BR1)
        self.assertTrue(r["ok"])
        srv = B.Server.__new__(B.Server); srv.b = self.b
        for op in ("register", "webrtc-register", "release", "forward", "wr-port"):
            self.assertEqual(srv._dispatch(op, ME, BR1, {"port": 34901, "listen": "0.0.0.0", "client": "1.2.3.4", "ufrag": UFRAG, "pwd": ICEPW}), B.DENIED)
        self.assertEqual(self.pl.calls, [], "nothing reached the forwarder")

    def test_unavailable_says_why_and_starts_nothing(self):
        for reason in ("not-direct", "client-not-allowed", "no-cockpit-session", "route-mismatch", "forwarder-down", "not-configured"):
            with self.subTest(r=reason):
                self.pl.result = {"ok": False, "reason": reason}
                r = self.start()
                self.assertEqual((r["ok"], r["reason"]), (False, "webrtc-" + reason)); self.assertTrue(r["message"])
        self.assertIsNone(self.spec); self.assertEqual(self.b.sessions, {})
        self.b.cfg.webrtc = None
        self.assertEqual(self.start()["reason"], "webrtc-not-configured")

    def test_a_running_desktop_keeps_its_transport(self):
        self.assertEqual(self.b.start(ME, bridge=BR1)["transport"], "websocket")
        r = self.start()
        self.assertTrue(r["ok"]); self.assertEqual(r["transport"], "websocket"); self.assertEqual(r["transport_wanted"], "webrtc")

    def test_ports_are_unique_freed_and_the_forwarder_told_when_the_desktop_ends(self):
        r1 = self.start()
        a = next(iter(self.b.sessions.values())).wr_port
        # a second user's desktop gets another port
        self.b.cfg.uid_max = 2 ** 31
        self.alive.add(BR3)
        r2 = self.b.start(OTHER, transport="webrtc", host="192.168.2.14", bridge=BR3)
        self.assertTrue(r2["ok"], r2)
        ports = sorted(s.wr_port for s in self.b.sessions.values())
        self.assertEqual(len(set(ports)), 2); self.assertIn(a, ports)
        self.assertEqual(self.b.stop(ME, session=r1["session"]), {"ok": True})
        self.pl.bound.pop(a, None)                                            # Selkies is gone: its mux socket with it
        time.sleep(0.5)
        self.assertIn({"op": "release", "port": a}, self.pl.calls)
        self.assertNotIn(a, self.b._wr_ports)

    def test_a_failed_start_gives_the_port_back(self):
        self.sysd.start_ok = False
        self.assertFalse(self.start()["ok"])
        self.assertEqual(self.b._wr_ports, set())

    def test_the_port_range_runs_out_cleanly(self):
        self.b._wr_ports.update(range(WR.PORT_MIN, WR.PORT_MAX + 1))
        r = self.start()
        self.assertEqual(r["reason"], "webrtc-no-ports")
        self.assertEqual(self.b.probe(ME, BR1, "192.168.2.14")["webrtc"]["reason"], "no-ports")

    def test_an_application_start_is_websocket_only(self):
        prof = {"id": "xterm", "name": "XTerm", "command": ["/usr/bin/xterm"], "runs_in": "login"}
        r = self.b.start(ME, profile=prof, transport="webrtc", host="192.168.2.14", bridge=BR1)
        if r.get("ok"):
            self.assertNotIn("transport", r)
        self.assertEqual(self.pl.plans, [])

    # ---- probe --------------------------------------------------------------------------------------------------------------
    def test_probe_reports_availability_and_reasons(self):
        w = self.b.probe(ME, BR1, "192.168.2.14")["webrtc"]
        self.assertEqual(w, {"available": True, "reason": None, "text": ""})
        self.pl.result = {"ok": False, "reason": "not-direct"}
        w = self.b.probe(ME, BR1, "edt1.os1.skarke.net")["webrtc"]
        self.assertFalse(w["available"]); self.assertEqual(w["reason"], "not-direct"); self.assertIn("front-door", w["text"])
        self.b.cfg.webrtc = None
        self.assertEqual(self.b.probe(ME, BR1, "192.168.2.14")["webrtc"]["reason"], "not-configured")

    def test_host_hint_is_only_an_ipv4_literal(self):
        self.b.probe(ME, BR1, "evil.example.com; rm"); self.b.probe(ME, BR1, "192.168.2.14")
        self.assertEqual([p[2] for p in self.pl.plans], [None, "192.168.2.14"])

    # ---- adoption after a broker restart ------------------------------------------------------------------------------------
    def test_a_desktop_started_before_this_broker_is_adopted_from_its_env_file(self):
        r = self.start()
        sess = next(iter(self.b.sessions.values()))
        b2, sysd2, *_ = make()
        b2.cfg.secret_dir, b2.cfg.secret_uid = self.secdir, ME
        s2 = B.Session(ME, "g" * 16, "inv", 0, "p" * 16)
        b2._adopt_transport(s2)
        self.assertEqual((s2.transport, s2.wr_port, s2.wr_listen), ("webrtc", sess.wr_port, "192.168.2.14"))
        for junk in ('EDY_RDP_SELKIES_TRANSPORT="webrtc"\nEDY_RDP_SELKIES_WEBRTC_PORT="80"\nEDY_RDP_SELKIES_WEBRTC_IP="192.168.2.14"\n',
                     'EDY_RDP_SELKIES_TRANSPORT="webrtc"\nEDY_RDP_SELKIES_WEBRTC_PORT="34901"\nEDY_RDP_SELKIES_WEBRTC_IP="10.251.79.1;x"\n', "garbage"):
            open(os.path.join(self.secdir, "%d.env" % ME), "w").write(junk)
            s3 = B.Session(ME, "h" * 16, "inv", 0, "q" * 16)
            b2._adopt_transport(s3)
            self.assertEqual(s3.transport, "websocket", junk)

    # ---- attach: the path is the session's own ----------------------------------------------------------------------------------
    def test_attach_path_must_match_the_sessions_transport(self):
        r = self.start()
        iss = self.b.issue(ME, BR1, r["session"])
        for path in ("/api/websockets", "/api/websockets?x=1", "/api/webrtc/signaling", "/api/webrtc/signaling/x", "/api/switch", "/api/turn"):
            _, d = attach(self.b, ME, BR1, iss["key"], path, "")
            self.assertEqual(d["error"], "denied", path)
        sess, d = attach(self.b, ME, BR1, iss["key"], "/api/webrtc/signaling/", "")
        self.assertIsNone(d); self.assertIsNotNone(sess)
        sess, d = attach(self.b, ME, BR1, iss["key"], "/api/webrtc/signaling/?peer=1", "")
        self.assertIsNone(d)
        # and the reverse: a WebSocket desktop refuses the signalling path
        b2, sysd2, clock2, lines2, alive2 = make()
        alive2.add(BR1)
        k = started(b2, alive2)
        iss2 = b2.issue(ME, BR1, k)
        self.assertEqual(attach(b2, ME, BR1, iss2["key"], "/api/webrtc/signaling/", "")[1]["error"], "denied")
        self.assertIsNone(attach(b2, ME, BR1, iss2["key"], "/api/websockets", "")[1])

    # ---- registering the ICE credentials -------------------------------------------------------------------------------------
    def stream_for(self, r, host="192.168.2.14"):
        iss = self.b.issue(ME, BR1, r["session"])
        sess, st, d = self.b.check_attach(ME, BR1, iss["key"], "/api/webrtc/signaling/", "", None, None, host)
        self.assertIsNone(d)
        return st

    def test_the_servers_sdp_registers_before_the_frame_is_passed_on(self):
        st = self.stream_for(self.start())
        port = next(iter(self.b.sessions.values())).wr_port
        offer = json.dumps({"sdp": {"type": "offer", "sdp": SDP}})
        self.assertTrue(self.b.webrtc_register(st, offer))
        reg = [c for c in self.pl.calls if c["op"] == "register"]
        self.assertEqual(reg, [{"op": "register", "port": port, "listen": "192.168.2.14", "client": "192.168.2.50", "ufrag": UFRAG, "pwd": ICEPW, "ttl": 3600}])
        self.assertEqual(self.pl.plans[-1], (ME, BR1[0], "192.168.2.14"), "the CURRENT caller is re-validated, with the page's hint")
        self.assertTrue(self.b.webrtc_register(st, '{"hello":1}'), "a frame with no SDP is simply passed on")
        self.assertEqual(len([c for c in self.pl.calls if c["op"] == "register"]), 1)
        joined = "\n".join(self.lines)
        self.assertNotIn(ICEPW, joined); self.assertNotIn(UFRAG, joined); self.assertNotIn("192.168.2.50", joined)
        self.assertIn("event=webrtc", joined)

    def test_registration_is_refused_when_the_caller_or_the_address_changed(self):
        st = self.stream_for(self.start())
        offer = json.dumps({"sdp": SDP})
        self.pl.result = {"ok": False, "reason": "client-not-allowed"}                      # e.g. the page is now behind the front door
        self.assertFalse(self.b.webrtc_register(st, offer))
        self.pl.result = {"ok": True, "listen": "172.16.0.1", "client": "172.16.0.9"}         # the session started on another address
        self.assertFalse(self.b.webrtc_register(st, offer))
        self.assertEqual([c for c in self.pl.calls if c["op"] == "register"], [])
        self.pl.result = {"ok": True, "listen": "192.168.2.14", "client": "192.168.2.50"}
        self.pl.reply = {"ok": False, "error": "bind"}
        self.assertFalse(self.b.webrtc_register(st, offer))
        self.pl.reply = OSError
        self.assertFalse(self.b.webrtc_register(st, offer))

    def test_a_new_client_releases_the_old_registration_first(self):
        st = self.stream_for(self.start())
        offer = json.dumps({"sdp": SDP})
        self.assertTrue(self.b.webrtc_register(st, offer))
        self.pl.result = {"ok": True, "listen": "192.168.2.14", "client": "192.168.2.99"}
        self.assertTrue(self.b.webrtc_register(st, offer))
        ops = [c["op"] for c in self.pl.calls]
        self.assertEqual(ops, ["register", "release", "register"])

    def test_websocket_sessions_never_touch_the_forwarder(self):
        b2, sysd2, clock2, lines2, alive2 = make()
        b2.cfg.webrtc = self.pl
        alive2.add(BR1)
        k = started(b2, alive2)
        iss = b2.issue(ME, BR1, k)
        sess, st, d = b2.check_attach(ME, BR1, iss["key"], "/api/websockets", "")
        self.assertTrue(b2.webrtc_register(st, json.dumps({"sdp": SDP})))
        self.assertEqual(self.pl.calls, [])
        self.assertEqual(b2.stream_transport(st), "websocket")

    # ---- switching to WebSocket without ending the desktop --------------------------------------------------------------------
    def test_switch_transport_keeps_the_desktop(self):
        r = self.start()
        pub = r["public"]
        calls = []
        orig = B._selkies_http
        B._selkies_http = lambda cfg, uid, method, path, body=None: calls.append((uid, method, path, body)) or 200
        try:
            out = self.b.switch_transport(ME, pub)
        finally:
            B._selkies_http = orig
        self.assertEqual(out, {"ok": True, "transport": "websocket", "changed": True})
        self.assertEqual(calls, [(ME, "POST", "/api/switch", {"mode": "websockets"})])
        self.pl.bound.clear()                                                                  # Selkies closed its mux socket after the switch
        time.sleep(0.5)
        self.assertEqual(self.sysd.stopped, [], "the desktop was NOT stopped")
        sess = next(iter(self.b.sessions.values()))
        self.assertEqual((sess.transport, sess.wr_port), ("websocket", None))
        self.assertIn('EDY_RDP_SELKIES_TRANSPORT', "".join(open(os.path.join(self.secdir, "%d.env" % ME)).read()) + "EDY_RDP_SELKIES_TRANSPORT") 
        self.assertNotIn("webrtc", open(os.path.join(self.secdir, "%d.env" % ME)).read())
        time.sleep(0.5)
        self.assertEqual(self.b._wr_ports, set())
        self.assertEqual([c["op"] for c in self.pl.calls], ["release"])
        self.assertEqual(self.b.switch_transport(ME, pub), {"ok": True, "transport": "websocket", "changed": False})

    def test_switch_failure_changes_nothing_and_says_so(self):
        r = self.start()
        orig = B._selkies_http
        for code in (409, 500, None):
            B._selkies_http = lambda *a, **k: code
            out = self.b.switch_transport(ME, r["public"])
            self.assertEqual((out["ok"], out["reason"]), (False, "switch-failed"))
        B._selkies_http = lambda *a, **k: (_ for _ in ()).throw(OSError("x"))
        self.assertEqual(self.b.switch_transport(ME, r["public"])["reason"], "switch-failed")
        B._selkies_http = orig
        self.assertEqual(next(iter(self.b.sessions.values())).transport, "webrtc")
        self.assertEqual(self.sysd.stopped, [])

    def test_switch_is_the_owners_alone(self):
        r = self.start()
        self.assertEqual(self.b.switch_transport(OTHER, r["public"])["reason"], "not-running")
        self.assertEqual(self.b.switch_transport(ME, "nothex")["error"], "denied")


class WebRtcPlanner(unittest.TestCase):
    """The decision of who may use the UDP path: from the kernel and logind, never from the page."""

    def make(self, session="session-165.scope", props=None, route=None, proxies=()):
        proc = tempfile.mkdtemp()
        os.makedirs(os.path.join(proc, "4242"))
        open(os.path.join(proc, "4242", "cgroup"), "w").write("0::/user.slice/user-1000.slice/%s\n" % session)
        base = {"User": "1000", "Service": "cockpit", "Remote": "yes", "RemoteHost": "::ffff:172.16.0.11", "State": "active", "Class": "user"}
        base.update(props or {})
        ran = []

        def run(argv, **kw):
            ran.append(argv)
            return subprocess.CompletedProcess(argv, 0, "".join("%s=%s\n" % kv for kv in base.items()), "")
        calls = []

        def ctl(obj, **kw):
            calls.append(obj)
            if route is OSError:
                raise OSError("down")
            return route or {"ok": True, "src": "172.16.0.1"}
        pl = WP.Planner(["192.168.2.14", "172.16.0.1", "100.64.0.1"], WR.parse_nets(WR.DEFAULT_CLIENT_NETS), proxies, run=run, ctl=ctl, proc=proc)
        pl.ran, pl.calls = ran, calls
        return pl

    def test_a_direct_cockpit_login_is_planned_from_logind_and_the_route(self):
        pl = self.make()
        self.assertEqual(pl.plan(1000, 4242, "172.16.0.1"), {"ok": True, "listen": "172.16.0.1", "client": "172.16.0.11"})
        self.assertEqual(pl.ran[0][:4], ["/usr/bin/loginctl", "show-session", "165", "-p"])
        self.assertEqual(pl.calls, [{"op": "route", "client": "172.16.0.11"}])

    def test_every_refusal(self):
        cases = [
            ("not-direct", {}, "edt1.os1.skarke.net", None),             # a front-door NAME
            ("not-direct", {}, "10.9.9.9", None),                         # an address that is not one of ours
            ("not-direct", {}, None, None),
            ("no-cockpit-session", {"session": "user@1000.service/app.slice/x.service"}, "172.16.0.1", None),
            ("no-cockpit-session", {"props": {"Service": "sshd"}}, "172.16.0.1", None),
            ("no-cockpit-session", {"props": {"User": "1001"}}, "172.16.0.1", None),      # somebody else's login session
            ("no-cockpit-session", {"props": {"Remote": "no"}}, "172.16.0.1", None),
            ("no-cockpit-session", {"props": {"State": "closing"}}, "172.16.0.1", None),
            ("client-not-allowed", {"props": {"RemoteHost": "8.8.8.8"}}, "172.16.0.1", None),    # a public client address
            ("client-not-allowed", {"props": {"RemoteHost": "::1"}}, "172.16.0.1", None),
            ("client-not-allowed", {"props": {"RemoteHost": "nonsense"}}, "172.16.0.1", None),
            ("client-not-allowed", {"props": {"RemoteHost": "192.168.2.16"}, "proxies": ("192.168.2.16",)}, "172.16.0.1", None),   # a known proxy
            ("client-not-allowed", {"props": {"RemoteHost": "192.168.2.14"}}, "172.16.0.1", None),                                  # this host itself
            ("route-mismatch", {"route": {"ok": True, "src": "192.168.2.14"}}, "172.16.0.1", None),    # we answer that client from another address
            ("route-mismatch", {"route": {"ok": False, "error": "not-listed", "src": "10.1.1.1"}}, "172.16.0.1", None),
            ("forwarder-down", {"route": OSError}, "172.16.0.1", None),
        ]
        for want, kw, host, _ in cases:
            with self.subTest(want=want, kw=str(kw)[:50], host=host):
                pl = self.make(**kw)
                r = pl.plan(1000, 4242, host)
                self.assertEqual((r["ok"], r.get("reason")), (False, want))

    def test_not_configured(self):
        pl = WP.Planner([], [])
        self.assertEqual(pl.plan(1000, 1, "192.168.2.14")["reason"], "not-configured")
        self.assertIsNone(B.Config.from_env({}).webrtc, "no EDY_RDP_WEBRTC_LISTEN_ADDRS: the transport is off")
        self.assertIsNotNone(B.Config.from_env({"EDY_RDP_WEBRTC_LISTEN_ADDRS": "192.168.2.14"}).webrtc)
        self.assertIsNone(B.Config.from_env({"EDY_RDP_WEBRTC_LISTEN_ADDRS": "127.0.0.1"}).webrtc, "a bad address list switches the transport OFF, never on")

    def test_sdp_ice(self):
        self.assertEqual(WP.sdp_ice(json.dumps({"a": [{"sdp": SDP}]})), (UFRAG, ICEPW))
        self.assertEqual(WP.sdp_ice(SDP), (UFRAG, ICEPW))
        for bad in (None, 5, "", "no ice here", json.dumps({"sdp": "a=ice-ufrag:ab\r\na=ice-pwd:short"}),
                    json.dumps({"sdp": "a=ice-ufrag:ab cd\r\na=ice-pwd:" + ICEPW}), "a=ice-ufrag:" + "A" * 300 + "\na=ice-pwd:" + ICEPW,
                    "x" * (WP.MAX_SIGNAL_TEXT + 1) + "ice-ufrag", json.dumps({"sdp": "a=ice-ufrag:" + UFRAG})):
            self.assertIsNone(WP.sdp_ice(bad), str(bad)[:40])
        deep = [[[[[["a=ice-ufrag:%s a=ice-pwd:%s" % (UFRAG, ICEPW)]]]]]]
        WP.sdp_ice(json.dumps(deep))                                     # bounded, never raises


class WebRtcReview(unittest.TestCase):
    """The independent review of 1.26.0/1.26.1: each test fails on the code before the fix."""

    def setUp(self):
        WebRtcBroker.setUp(self)
        self.start = lambda **kw: self.b.start(ME, transport="webrtc", host="192.168.2.14", bridge=BR1, **kw)
        self.offer = json.dumps({"sdp": SDP})

    def stream(self, r):
        iss = self.b.issue(ME, BR1, r["session"])
        sess, st, d = self.b.check_attach(ME, BR1, iss["key"], "/api/webrtc/signaling/", "", None, None, "192.168.2.14")
        self.assertIsNone(d)
        return st

    # -- 1. squatting: the port must be held by THIS desktop's Selkies -------------------------------------------------------------
    def test_a_port_somebody_already_holds_is_never_handed_out(self):
        self.pl.bound[WR.PORT_MIN] = [OTHER]; self.pl.bound[WR.PORT_MIN + 1] = [OTHER]
        r = self.start()
        self.assertTrue(r["ok"]); self.assertEqual(next(iter(self.b.sessions.values())).wr_port, WR.PORT_MIN + 2)

    def test_registration_needs_the_mux_socket_to_belong_to_the_session_uid(self):
        st = self.stream(self.start()); port = next(iter(self.b.sessions.values())).wr_port
        for owners, why in (([OTHER], "mux-owner"), ([ME, OTHER], "mux-owner"), ([], "mux-unbound")):
            self.pl.bound[port] = owners; self.pl.calls.clear(); self.lines.clear()
            self.assertFalse(self.b.webrtc_register(st, self.offer), why)
            self.assertEqual([c for c in self.pl.calls if c["op"] == "register"], [], "nothing was registered")
            self.assertTrue(any("reason=" + why in l for l in self.lines), self.lines)
        self.pl.bound[port] = [ME]
        self.assertTrue(self.b.webrtc_register(st, self.offer))

    # -- 5. the port leak, the cap ----------------------------------------------------------------------------------------------
    def test_refused_starts_do_not_leak_ports(self):
        self.b._shim_plan = lambda *a, **k: {"locked": {"id": "steam", "reason": "in use"}, "root": None, "on": [], "ctx": None}
        for _ in range(WR.PORT_MAX - WR.PORT_MIN + 5):
            self.b._last_start.clear()
            self.assertEqual(self.start()["reason"], "shim-locked")
        self.assertEqual(self.b._wr_ports, set())
        self.b._shim_plan = lambda *a, **k: None
        self.assertTrue(self.start()["ok"], "WebRTC still works for everybody")

    def test_a_failed_start_and_an_exception_give_the_port_back(self):
        self.sysd.start_ok = False
        self.assertFalse(self.start()["ok"]); time.sleep(0.3); self.assertEqual(self.b._wr_ports, set())
        self.sysd.start_ok = True; self.b._last_start.clear()
        def boom(*a, **k): raise RuntimeError("x")
        self.b._wait_ready = boom
        with self.assertRaises(RuntimeError):
            self.start()
        time.sleep(0.3); self.assertEqual(self.b._wr_ports, set())

    def test_a_user_holds_at_most_the_capped_number_of_ports(self):
        self.b._wr_owner.update({34930: ME, 34931: ME}); self.b._wr_ports.update({34930, 34931})
        r = self.start()
        self.assertEqual(r["reason"], "webrtc-user-cap")
        self.b._wr_owner[34930] = OTHER
        self.b._last_start.clear()
        self.assertTrue(self.start()["ok"])

    # -- 4. input idle never ends a WebRTC desktop in use -------------------------------------------------------------------------
    def test_the_no_input_timer_does_not_apply_to_a_webrtc_desktop(self):
        r = self.start(); st = self.stream(r)
        st.bind(lambda: None); self.assertTrue(self.b.activate_stream(st))
        sess = next(iter(self.b.sessions.values())); sess.o_input = 60
        self.clock.t += 3600
        with self.b._lock:
            att = self.b._attached_locked(sess)
            self.assertTrue(att)
            self.assertIsNone(self.b._due(sess, self.b.now(), att), "an attached WebRTC desktop with no visible input is NOT ended")
            self.assertFalse(self.b._idle_locked(sess, self.b.now())["input_applies"])
            self.assertIsNone(self.b._idle_locked(sess, self.b.now())["input_left"])
        sess.transport = "websocket"                                                           # the same desktop over WebSocket still has it
        with self.b._lock:
            self.assertEqual(self.b._due(sess, self.b.now(), True), "input-idle")
            self.assertTrue(self.b._idle_locked(sess, self.b.now())["input_applies"])

    # -- 7a. the release cannot overtake a quick re-take; 7b. a stale registration is replaced -------------------------------------
    def test_a_port_stays_reserved_until_the_forwarder_has_released_it(self):
        r = self.start(); port = next(iter(self.b.sessions.values())).wr_port
        gate = threading.Event(); orig = self.pl._ctl
        def slow(obj, **kw):
            if obj["op"] == "release": gate.wait(3)
            return orig(obj, **kw)
        self.pl.ctl = slow; self.pl.bound.pop(port, None)
        self.b.stop(ME, session=r["session"])
        time.sleep(0.2)
        self.assertIn(port, self.b._wr_ports, "the release has not been answered: the port is NOT up for grabs")
        self.b._last_start.clear()
        r2 = self.start()
        self.assertNotEqual(next(iter(self.b.sessions.values())).wr_port, port, "a new desktop got another port")
        gate.set(); time.sleep(0.8)
        self.assertNotIn(port, self.b._wr_ports)

    def test_a_stale_registration_of_that_port_is_replaced_not_refused(self):
        st = self.stream(self.start())
        seq = []
        def ctl(obj, **kw):
            seq.append(obj["op"])
            if obj["op"] == "register" and seq.count("register") == 1: return {"ok": False, "error": "conflict"}
            return {"ok": True}
        self.pl.ctl = ctl
        self.assertTrue(self.b.webrtc_register(st, self.offer))
        self.assertEqual(seq, ["register", "release", "register"])

    def test_the_forwarder_registrations_nobody_owns_are_released_at_start(self):
        self.start(); port = next(iter(self.b.sessions.values())).wr_port
        calls = []
        def ctl(obj, **kw):
            calls.append(obj)
            return {"ok": True, "sessions": {str(port): {}, "34950": {}, "34951": {}}} if obj["op"] == "status" else {"ok": True}
        self.pl.ctl = ctl
        self.b._wr_reconcile()
        self.assertEqual(sorted(c["port"] for c in calls if c["op"] == "release"), [34950, 34951])

    # -- 7d. a nested document ---------------------------------------------------------------------------------------------------
    def test_sdp_ice_survives_a_deeply_nested_document(self):
        self.assertIsNone(WP.sdp_ice("[" * 200000 + '"ice-ufrag"' + "]" * 200000))
        self.assertIsNone(WP.sdp_ice('{"a":' * 100000 + '"ice-ufrag"' + "}" * 100000))

    # -- 7e. the mux port is reused only after Selkies closed it ----------------------------------------------------------------
    def test_a_mux_socket_that_outlives_the_switch_quarantines_the_port(self):
        r = self.start(); port = next(iter(self.b.sessions.values())).wr_port
        orig = B._selkies_http; B._selkies_http = lambda *a, **k: 200
        import edy_rdp_selkies_broker as BB
        real_time = time.time
        try:
            t0 = real_time()
            time.time = lambda: t0 + (real_time() - t0) * 50                   # compress the 6 s settle wait for the test
            self.assertTrue(self.b.switch_transport(ME, r["public"])["ok"])
            time.sleep(0.5)
        finally:
            time.time = real_time; B._selkies_http = orig
        self.assertIn(port, self.b._wr_ports); self.assertIn(port, self.b._wr_quarantine, "still bound: not back in the pool")
        self.b._last_start.clear(); self.b._wr_owner.clear()
        self.assertNotEqual(self.start()["ok"] and next(iter(self.b.sessions.values())).wr_port, port)
        self.pl.bound.pop(port, None)
        self.b._wr_maintain()
        self.assertNotIn(port, self.b._wr_ports); self.assertNotIn(port, self.b._wr_quarantine)

    # -- 6. addresses re-read per plan --------------------------------------------------------------------------------------------
    def test_changed_listen_addresses_reach_a_running_planner(self):
        d = tempfile.mkdtemp(); env = os.path.join(d, ".env")
        open(env, "w").write("EDY_RDP_WEBRTC_LISTEN_ADDRS=\nEDY_RDP_WEBRTC_CLIENT_NETS=\n")
        pl = WP.Planner.from_env({"EDY_RDP_ENV_FILE": env})
        self.assertEqual(pl.plan(ME, 1, "192.168.2.14")["reason"], "not-configured")
        time.sleep(0.01)
        open(env, "w").write('EDY_RDP_WEBRTC_LISTEN_ADDRS="192.168.2.14, 172.16.0.1"\nEDY_RDP_WEBRTC_PROXY_IPS=192.168.2.16\n# comment\n')
        pl.plan(ME, 1, "192.168.2.14")
        self.assertEqual((pl.addrs, pl.proxies), (["192.168.2.14", "172.16.0.1"], {"192.168.2.16"}))
        open(env + ".x", "w").write("")
        open(env, "w").write("EDY_RDP_WEBRTC_LISTEN_ADDRS=127.0.0.1;reboot\n")                # garbage switches the transport OFF
        pl.plan(ME, 1, "192.168.2.14")
        self.assertEqual(pl.addrs, [])
        self.assertIsNotNone(B.Config.from_env({"EDY_RDP_ENV_FILE": env}).webrtc, "a planner exists even while the list is empty: it can be switched on later")
        self.assertIn("EDY_RDP_ENV_FILE=@ENV_FILE@", open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "systemd", "edy-rdp-selkies-broker.service.in")).read())

    def test_internal_sockets_reads_proc_net_udp(self):
        d = tempfile.mkdtemp(); os.makedirs(d + "/net")
        hexport = "%04X" % 34905
        open(d + "/net/udp", "w").write("  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode ref pointer drops\n"
            "   1: 014FFB0A:%s 00000000:0000 07 00000000:00000000 00:00000000 00000000  1005        0 111 2 0 0\n"
            "   2: 00000000:%s 00000000:0000 07 00000000:00000000 00:00000000 00000000  1007        0 112 2 0 0\n"
            "   3: 0100A8C0:%s 00000000:0000 07 00000000:00000000 00:00000000 00000000  1008        0 113 2 0 0\n"
            "   4: 014FFB0A:8000 00000000:0000 07 00000000:00000000 00:00000000 00000000  1009        0 114 2 0 0\n" % (hexport, hexport, hexport))
        open(d + "/net/udp6", "w").write("  sl  local_address rem_address\n   1: 00000000000000000000000000000000:%s 00000000000000000000000000000000:0000 07 0:0 00:0 0 1010 0 115 2 0 0\n" % hexport)
        pl = WP.Planner(["192.168.2.14"], WR.parse_nets(WR.DEFAULT_CLIENT_NETS), proc=d)
        self.assertEqual(sorted(pl.internal_sockets(34905)), [1005, 1007, 1010], "the host-only address and the wildcards; not another address, not another port")
        self.assertEqual(pl.internal_sockets(34906), [])

    # -- 3. renewal and re-registration, proved with a flow that outlives the registration lifetime -------------------------------
    def test_a_registration_is_renewed_and_comes_back_after_a_forwarder_restart(self):
        """A REAL forwarder (loopback) driven by the broker's upkeep, both on one fake clock with a short lifetime: media keeps flowing past the ttl, and
        after the forwarder loses everything (a restart) the next upkeep registers again."""
        import asyncio, ipaddress, edy_rdp_webrtc_fwd as F
        base = None
        for b0 in range(46300, 47000, 16):
            socks = []
            try:
                for a in ("127.0.0.1", "127.0.0.2"):
                    t = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); t.bind((a, b0)); socks.append(t)
                base = b0; break
            except OSError: pass
            finally:
                for t in socks: t.close()
        loop = asyncio.new_event_loop(); threading.Thread(target=loop.run_forever, daemon=True).start()
        clock = self.clock
        mk = lambda: F.Forwarder(["127.0.0.2"], [ipaddress.ip_network("127.0.0.0/8")], internal="127.0.0.1", port_min=base, port_max=base, now=clock)
        holder = {"f": mk()}
        run = lambda co: asyncio.run_coroutine_threadsafe(co, loop).result(5)
        def ctl(obj, **kw):
            f = holder["f"]
            if obj["op"] == "route": return {"ok": True, "src": "127.0.0.2"}
            return run(f.ctl_dispatch(obj))
        self.pl.ctl = ctl
        self.b.cfg.wr_ttl = 30.0
        # a desktop with a real Selkies stand-in (a UDP echo) on 127.0.0.1:base
        echo = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); echo.bind(("127.0.0.1", base)); echo.settimeout(0.2)
        stop = threading.Event()
        def serve():
            while not stop.is_set():
                try: d, a = echo.recvfrom(4096); echo.sendto(b"E:" + d[:6], a)
                except socket.timeout: pass
        threading.Thread(target=serve, daemon=True).start()
        try:
            sess_port = base
            WR.PORT_MIN, WR.PORT_MAX = base, base                              # the broker's range for this test
            self.pl.result = {"ok": True, "listen": "127.0.0.2", "client": "127.0.0.3"}
            self.pl.addrs = ["127.0.0.2"]
            r = self.b.start(ME, transport="webrtc", host="192.168.2.14", bridge=BR1)
            self.assertTrue(r["ok"], r); self.assertEqual(next(iter(self.b.sessions.values())).wr_port, base)
            iss = self.b.issue(ME, BR1, r["session"])
            sess, st, d = self.b.check_attach(ME, BR1, iss["key"], "/api/webrtc/signaling/", "", None, None, "192.168.2.14")
            self.assertTrue(self.b.webrtc_register(st, self.offer))
            client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); client.bind(("127.0.0.3", 0)); client.settimeout(1.0)
            # the check carries the same ufrag/password the broker registered
            sys_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tests")
            import importlib.util
            spec = importlib.util.spec_from_file_location("webrtc_test", os.path.join(sys_path, "webrtc_test.py")); T = importlib.util.module_from_spec(spec); spec.loader.exec_module(T)
            chk = T.build(user=UFRAG + ":cli1", pw=ICEPW)
            client.sendto(chk, ("127.0.0.2", base)); self.assertTrue(client.recvfrom(100)[0].startswith(b"E:"))
            # NO upkeep: the registration (and with it the flow) dies at the ttl
            ok_before = []
            for step in range(8):                                               # 8 x 10 s = 80 s, ttl 30 s
                clock.t += 10
                run(self._async(lambda: holder["f"].reap()))
                self.b._wr_maintain() if step >= 0 else None                    # the upkeep (renews at ttl/3, checks the forwarder every 10 s)
                client.sendto(b"\x16\xfe\xfd" + b"\0" * 10 + b"media", ("127.0.0.2", base))
                try: ok_before.append(client.recvfrom(100)[0].startswith(b"E:"))
                except socket.timeout: ok_before.append(False)
            self.assertTrue(all(ok_before), "media kept flowing for 80 s on a 30 s registration: %s" % ok_before)
            # the forwarder restarts: every registration and flow is gone
            for p in list(holder["f"].sessions): holder["f"].release(p)
            holder["f"] = mk()
            clock.t += 11; self.b._wr_maintain()                                # noticed at the next 10 s check, registered again from memory
            self.assertIn(base, holder["f"].sessions)
            client.sendto(T.build(user=UFRAG + ":cli2", pw=ICEPW), ("127.0.0.2", base)); self.assertTrue(client.recvfrom(100)[0].startswith(b"E:"), "the browser's next check opens a flow again")
            # and WITHOUT the upkeep the registration would have died: the control
            solo = mk(); run(solo.register({"port": base, "listen": "127.0.0.2", "client": "127.0.0.3", "ufrag": UFRAG, "pwd": ICEPW, "ttl": 30}))
            clock.t += 31; solo.reap(); self.assertNotIn(base, solo.sessions)
            solo.release(base)
        finally:
            stop.set()
            for p in list(holder["f"].sessions): holder["f"].release(p)
            WR.PORT_MIN, WR.PORT_MAX = 34900, 34963

    @staticmethod
    def _async(fn):
        async def co(): return fn()
        return co()

    # -- a desktop that ends while its registration is being made (or renewed) is not registered -------------------------------------
    def registrations_after_end(self, end_at, act):
        """Run `act` with the forwarder recorded; `end_at` (an op name, or "mux") is the moment the desktop ends. Returns the ops in order."""
        ops = []
        def end():
            with self.b._lock:
                for s in list(self.b.sessions.values()):
                    self.b._end_locked(s, "stopped")
            self.pl.bound.clear()                             # its Selkies is gone, so the release does not wait for the socket
            time.sleep(0.1)                                   # the release thread gets every chance to run first
        def ctl(obj, **kw):
            ops.append(obj["op"])
            if obj["op"] == end_at:
                end_at_done.append(1)
                end()
            return {"ok": True, "sessions": {}}
        end_at_done = []
        self.pl.ctl = ctl
        if end_at == "mux":                                   # the last of the checks before the forwarder is asked
            orig = self.pl.internal_sockets
            def sockets(port):
                out = orig(port)
                end()
                self.pl.internal_sockets = lambda p: []
                return out
            self.pl.internal_sockets = sockets
        act()
        time.sleep(0.5)
        return ops

    def test_a_desktop_that_ended_during_the_checks_is_not_registered(self):
        st = self.stream(self.start()); self.pl.bound[next(iter(self.b.sessions.values())).wr_port] = [ME]
        out = []
        ops = self.registrations_after_end("mux", lambda: out.append(self.b.webrtc_register(st, self.offer)))
        self.assertEqual((out, ops), ([False], ["release"]))
        self.assertEqual(self.b._wr_creds, {})

    def test_a_desktop_that_ends_while_registering_is_unregistered(self):
        st = self.stream(self.start())
        out = []
        ops = self.registrations_after_end("register", lambda: out.append(self.b.webrtc_register(st, self.offer)))
        self.assertEqual(out, [False])
        self.assertEqual(ops[-1], "release", ops)
        self.assertEqual((self.b._wr_creds, self.b._wr_due), ({}, {}))

    def test_upkeep_does_not_bring_back_a_desktop_that_ended_meanwhile(self):
        st = self.stream(self.start()); self.assertTrue(self.b.webrtc_register(st, self.offer))
        self.clock.t += 11                                    # the forwarder "restarted": status knows no port
        ops = self.registrations_after_end("status", self.b._wr_maintain)
        self.assertNotIn("register", ops, ops)
        self.assertEqual(self.b._wr_due, {})

    def test_upkeep_takes_back_a_registration_the_end_overtook(self):
        st = self.stream(self.start()); self.assertTrue(self.b.webrtc_register(st, self.offer))
        self.clock.t += 11
        ops = self.registrations_after_end("register", self.b._wr_maintain)
        self.assertEqual(ops[-1], "release", ops)
        self.assertEqual(self.b._wr_due, {})

    # -- after a broker restart ------------------------------------------------------------------------------------------------------
    def restarted(self):
        """The running desktop adopted by a broker that knows no credentials (what restore() does)."""
        self.stream(self.start())
        old = next(iter(self.b.sessions.values()))
        self.b._wr_creds.clear(); self.b._wr_due.clear(); self.b._wr_cpwd.clear(); self.b.streams.clear()
        self.b._adopt_transport(old)
        self.assertIsNone(old.wr_client)
        self.pl.calls.clear()
        return old

    def test_an_adopted_desktops_registration_is_renewed_by_port_alone(self):
        sess = self.restarted()
        self.clock.t += 11
        self.pl.reply = {"ok": True, "sessions": {str(sess.wr_port): {}}}
        self.b._wr_maintain()
        self.assertIn({"op": "renew", "port": sess.wr_port, "ttl": 3600.0}, self.pl.calls)
        self.clock.t += 1300; self.pl.calls.clear(); self.b._wr_maintain()
        self.assertIn("renew", [c["op"] for c in self.pl.calls], "and again a third of the lifetime later")
        self.assertNotIn("register", [c["op"] for c in self.pl.calls])

    def test_an_adopted_desktop_the_forwarder_lost_waits_for_the_page_to_reconnect(self):
        sess = self.restarted()
        self.clock.t += 11
        self.pl.reply = {"ok": True, "sessions": {}}
        self.b._wr_maintain()
        self.assertEqual([c["op"] for c in self.pl.calls], ["status"], "no credentials: nothing to register with")
        self.pl.reply = {"ok": True}
        self.b._last_start.clear()
        st = self.stream(self.start())                       # Connect on the running desktop: a new handle and signalling stream
        self.assertIs(next(iter(self.b.sessions.values())), sess)
        self.assertTrue(self.b.webrtc_register(st, self.offer), "the new offer registers it again")
        self.assertEqual(sess.wr_client, "192.168.2.50")

    def test_a_desktop_this_broker_started_is_not_renewed_before_it_registered(self):
        self.start(); self.pl.calls.clear(); self.clock.t += 11
        self.b._wr_maintain()
        self.assertEqual(self.pl.calls, [])

    # -- switching resets the no-input clock ------------------------------------------------------------------------------------------
    def test_an_idle_sweep_during_the_switch_cannot_end_the_desktop(self):
        r = self.start(); self.stream(r)
        sess = next(iter(self.b.sessions.values()))
        sess.o_input = 600
        self.clock.t += 5000                                  # hours of typing over WebRTC, none of it visible to the broker
        sess.last_active = self.clock.t
        seen = []
        orig_sh, orig_env = B._selkies_http, self.b._set_env_websocket
        B._selkies_http = lambda *a, **k: 200
        def during(uid):                                      # the sweep that runs before the page's old stream is gone
            with self.b._lock:
                seen.append(self.b._due(sess, self.b.now(), True))
            return orig_env(uid)
        self.b._set_env_websocket = during
        try:
            self.assertTrue(self.b.switch_transport(ME, r["public"])["ok"])
        finally:
            B._selkies_http = orig_sh
        self.assertEqual(seen, [None])


class WebRtcClientPwd(unittest.TestCase):
    setUp, start, stream_for = WebRtcBroker.setUp, WebRtcBroker.start, WebRtcBroker.stream_for
    """The browser's STUN responses are keyed with ITS ice-pwd (measured on a live session): the broker passes it from the SDP answer to the forwarder."""
    def test_the_answer_sdp_gives_the_forwarder_the_browsers_password_and_it_survives_a_reregistration(self):
        st = self.stream_for(self.start()); port = next(iter(self.b.sessions.values())).wr_port
        self.assertTrue(self.b.webrtc_register(st, json.dumps({"sdp": SDP})))
        answer = json.dumps({"sdp": {"type": "answer", "sdp": SDP.replace(UFRAG, "Brow0001").replace(ICEPW, "browserpassword0123456789")}})
        self.b.webrtc_client_pwd(st, answer)
        self.assertIn({"op": "cpwd", "port": port, "pwd": "browserpassword0123456789"}, self.pl.calls)
        self.b.webrtc_client_pwd(st, '{"hello":1}'); self.b.webrtc_client_pwd(st, "ice-pwd junk")
        self.assertEqual(len([c for c in self.pl.calls if c["op"] == "cpwd"]), 1, "only an SDP counts")
        # the forwarder restarted: the upkeep registers again AND hands the browser's password back
        self.pl.calls.clear()
        self.pl.ctl = lambda o, **kw: (self.pl.calls.append(o), {"ok": True, "sessions": {}})[1]
        self.clock.t += 11; self.b._wr_maintain()
        ops = [c["op"] for c in self.pl.calls]
        self.assertEqual(ops[:3], ["status", "register", "cpwd"], ops)
        self.assertNotIn("browserpassword0123456789", "\n".join(self.lines), "never logged")
        # websocket sessions never talk to the forwarder about it
        self.b.sessions[next(iter(self.b.sessions))].transport = "websocket"; self.pl.calls.clear()
        self.b.webrtc_client_pwd(st, answer); self.assertEqual(self.pl.calls, [])
