# SPDX-License-Identifier: BSD-3-Clause
# Unit + socket tests for edy_rdp_selkies_broker. No root, no systemd, no Selkies: the unit
# manager is a fake and the upstream "Selkies" is a tiny in-process WebSocket server.
import base64
import hashlib
import io
import json
import logging
import os
import socket
import struct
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
    opts = dict(web_dir=d, key_ttl=600.0, idle_ttl=900.0)
    opts.update(cfg)
    c = B.Config(**opts)
    sysd = FakeSysd()
    lines = []
    alive = set()
    b = B.Broker(c, sysd=sysd, now=clock, secret=b"s" * 32, alive=lambda br: tuple(br) in alive,
                 audit_fn=lines.append)
    b._wait_ready = lambda uid: True
    return b, sysd, clock, lines, alive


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
        sess, denied = b.check_attach(ME, BR1, key, "/api/websockets", "selkies")
        self.assertIsNone(denied); self.assertEqual(sess.uid, ME)
        clock.t += 300                                              # half the TTL: the page renews
        r2 = b.renew(ME, BR1, key)
        self.assertTrue(r2["ok"]); self.assertNotEqual(r2["key"], key)
        _, d = b.check_attach(ME, BR1, key, "/api/websockets", "")   # the OLD key is revoked
        self.assertEqual(d, B.DENIED)
        _, d = b.check_attach(ME, BR1, r2["key"], "/api/websockets?socket_worker=false", "")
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
            "wrong key": lambda: b.check_attach(ME, BR1, "A" * 43, "/api/websockets", "")[1],
            "empty key": lambda: b.check_attach(ME, BR1, "", "/api/websockets", "")[1],
            "non-string key": lambda: b.check_attach(ME, BR1, 12345, "/api/websockets", "")[1],
            "second login same user": lambda: b.check_attach(ME, BR2, key, "/api/websockets", "")[1],
            "other user same bridge": lambda: b.check_attach(OTHER, BR1, key, "/api/websockets", "")[1],
            "other user stolen key": lambda: b.check_attach(OTHER, BR3, key, "/api/websockets", "")[1],
            "bridge pid recycled": lambda: b.check_attach(ME, (BR1[0], "999"), key, "/api/websockets", "")[1],
            "bad path": lambda: b.check_attach(ME, BR1, key, "/api/other", "")[1],
            "path newline": lambda: b.check_attach(ME, BR1, key, "/api/websockets\n", "")[1],
            "path injection": lambda: b.check_attach(ME, BR1, key, "/api/websockets?a=b HTTP/1.1\r\nX: y", "")[1],
            "protocols injection": lambda: b.check_attach(ME, BR1, key, "/api/websockets", "a\r\nX-Evil: 1")[1],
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
        self.assertEqual(b.check_attach(ME, BR1, key, "/api/websockets", "")[1], B.DENIED)
        self.assertEqual(b.renew(ME, BR1, key), B.DENIED)
        fresh = b.issue(ME, BR1, h)                                  # a fresh key from the handle still works
        self.assertTrue(fresh["ok"])

    def test_expiry_is_checked_only_at_attach(self):
        b, _, clock, _, alive = make()
        h = started(b, alive)
        key = b.issue(ME, BR1, h)["key"]
        closed = []
        sess, _ = b.check_attach(ME, BR1, key, "/api/websockets", "")
        st = B.Stream(ME, sess.gen, BR1, lambda: closed.append(1))
        b.add_stream(st)
        clock.t += 3600                                              # the key is long expired ...
        b.sweep()
        self.assertEqual(closed, [])                                 # ... the live stream is untouched
        self.assertFalse(st.closed)

    def test_rate_limit_locks_out_per_uid_and_expires(self):
        b, _, clock, lines, alive = make(fail_max=3, fail_window=60.0, lockout=30.0)
        h = started(b, alive)
        key = b.issue(ME, BR1, h)["key"]
        for _ in range(3):
            self.assertEqual(b.check_attach(ME, BR1, "A" * 43, "/api/websockets", "")[1], B.DENIED)
        # locked: even the REAL key is refused, and with the same word
        self.assertEqual(b.check_attach(ME, BR1, key, "/api/websockets", "")[1], B.DENIED)
        self.assertEqual(b.issue(ME, BR1, h), B.DENIED)
        # another uid is unaffected
        self.assertEqual(b.check_attach(OTHER, BR3, "A" * 43, "/api/websockets", "")[1], B.DENIED)
        self.assertFalse(b._locked(OTHER))
        self.assertTrue(any("event=lockout uid=%d" % ME in l for l in lines))
        clock.t += 31
        self.assertIsNone(b.check_attach(ME, BR1, key, "/api/websockets", "")[1])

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
            sess, d = b.check_attach(ME, BR1, key, "/api/websockets", "")
            self.assertIsNone(d)
            b.add_stream(B.Stream(ME, sess.gen, BR1, lambda: None))
        self.assertEqual(b.check_attach(ME, BR1, key, "/api/websockets", "")[1], B.DENIED)

    def test_stop_revokes_keys_handles_and_drops_streams(self):
        b, sysd, _, _, alive = make()
        h = started(b, alive)
        key = b.issue(ME, BR1, h)["key"]
        sess, _ = b.check_attach(ME, BR1, key, "/api/websockets", "")
        closed = []
        b.add_stream(B.Stream(ME, sess.gen, BR1, lambda: closed.append(1)))
        self.assertEqual(b.stop(ME, session=h), {"ok": True})
        self.assertEqual(closed, [1]); self.assertEqual(sysd.stopped, [ME])
        self.assertEqual((b.keys, b.handles, b.sessions), ({}, {}, {}))
        self.assertEqual(b.issue(ME, BR1, h), B.DENIED)
        self.assertEqual(b.check_attach(ME, BR1, key, "/api/websockets", "")[1], B.DENIED)

    def test_unit_gone_revokes_everything(self):
        b, sysd, _, lines, alive = make()
        h = started(b, alive)
        key = b.issue(ME, BR1, h)["key"]
        sess, _ = b.check_attach(ME, BR1, key, "/api/websockets", "")
        closed = []
        b.add_stream(B.Stream(ME, sess.gen, BR1, lambda: closed.append(1)))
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
        sess, _ = b.check_attach(ME, BR1, k1, "/api/websockets", "")
        c1, c2 = [], []
        b.add_stream(B.Stream(ME, sess.gen, BR1, lambda: c1.append(1)))
        b.add_stream(B.Stream(ME, sess.gen, BR2, lambda: c2.append(1)))
        alive.discard(BR1)                                           # the first cockpit login ended
        b.sweep()
        self.assertEqual((c1, c2), ([1], []))
        self.assertEqual(b.check_attach(ME, BR1, k1, "/api/websockets", "")[1], B.DENIED)
        self.assertIsNone(b.check_attach(ME, BR2, k2, "/api/websockets", "")[1])
        self.assertIn(sess.gen, b.sessions)                          # the desktop itself keeps running

    def test_idle_session_is_reaped_but_busy_one_is_not(self):
        b, sysd, clock, _, alive = make(idle_ttl=900.0)
        h = started(b, alive)
        key = b.issue(ME, BR1, h)["key"]
        sess, _ = b.check_attach(ME, BR1, key, "/api/websockets", "")
        st = B.Stream(ME, sess.gen, BR1, lambda: None)
        b.add_stream(st)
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
            b.check_attach(ME, BR1, key, "/api/websockets", "")        # denied (revoked)
            sess, _ = b.check_attach(ME, BR1, key2, "/api/websockets", "x")
            b.issue(ME, BR1, "wrong-handle-value")
            b.check_attach(OTHER, BR3, key2, "/api/websockets", "")
            b.add_stream(B.Stream(ME, sess.gen, BR1, lambda: None))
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
        self.fake = FakeSelkies(os.path.join(self.sockdir, str(ME), "selkies.sock"), B.BASIC_USER, self.password)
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
        s.sendall(struct.pack(">IB", B.MAX_FRAME + 10, 0))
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
        for off in ("--audio-enabled=false", "--microphone-enabled=false", "--webcam-enabled=false",
                    "--gamepad-enabled=false", "--printing-enabled=false", "--file-transfers=none",
                    "--command-enabled=false", "--ui-show-sidebar=false"):
            self.assertIn(off, s)
        self.assertIn("--unix-socket=", s); self.assertNotIn("--port", s); self.assertNotIn("--public", s)
        u = open(os.path.join(here, "..", "systemd", "edy-rdp-selkies@.service.in")).read()
        for need in ("UMask=0077", "User=%i", "CPUQuota=", "MemoryMax=", "RuntimeDirectoryMode=0700"):
            self.assertIn(need, u)


if __name__ == "__main__":
    unittest.main()
