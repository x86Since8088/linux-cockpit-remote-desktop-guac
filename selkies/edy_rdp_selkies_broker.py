#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
#
# edy_rdp_selkies_broker -- the ROOT broker between a Cockpit bridge and a user's Selkies
# streaming session (the optional "Streaming: Selkies" choice of the Isolated desktop).
#
# Why a broker. cockpit-ws never forwards a browser cookie to the bridge, so a cookie
# cannot be the credential for a backend reached through Cockpit. The credential is a
# short-lived random KEY that lives only in the plugin page's memory, and is checked
# here, by a process that knows WHO is asking: SO_PEERCRED gives the uid and pid of the
# connecting cockpit-bridge, the kernel guarantees both.
#
# What it enforces (docs/SELKIES.md has the longer version):
#   * issue   -- authenticated by SO_PEERCRED uid against the session table. The key is
#                secrets.token_urlsafe(32); ONLY HMAC-SHA256(secret, key) is stored,
#                bound to uid + HMAC(session handle) + bridge (pid, starttime) + exp.
#   * renew   -- the old key plus the same bridge; the old key is revoked.
#   * attach  -- the key is checked HERE and only here (an expired key never drops a
#                live stream). Comparisons are constant time. EVERY failure answers the
#                one uniform {"ok": false, "error": "denied"}; failures are rate limited
#                per uid, and the lockout answers the same word.
#   * session handles are returned once and stored only as HMAC(secret, handle); the
#     admin surface (list/stop) speaks PUBLIC handles, never the secret one.
#   * the upstream Selkies basic-auth password is read from a root-owned file written at
#     each unit start; it is injected into the upstream handshake and never reaches the
#     browser. The HMAC secret is random and in memory: a restart invalidates every key
#     and drops every stream.
#   * keys and streams are revoked when the session ends (unit stopped / idle reaped /
#     explicit stop) or when the bridge pid that owns them exits.
#   * audit log lines never contain a key, a handle or a password.
#
# Wire format (the plugin shim speaks it over a Cockpit `stream` channel to this unix
# socket): frames of  uint32 BE length(type+payload) | uint8 type | payload.
#   type 0 = JSON control message, 1 = WebSocket text message, 2 = WebSocket binary.
# One short connection per issue/renew/start/stop/probe/list call; one long connection
# per attach (after {"ok": true} the connection carries the WebSocket messages).

import base64
import collections
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import select
import socket
import stat
import struct
import subprocess
import sys
import threading
import time

log = logging.getLogger("edy-rdp-selkies-broker")

DENIED = {"ok": False, "error": "denied"}
PINNED_VERSION = "2.3.0"            # the Selkies release deploy.sh --with-selkies installs
MAX_FRAME = 16 * 1024 * 1024
SOCK_DIR = "/run/edy-rdp-selkies"          # <uid>/selkies.sock lives here (user-owned 0700)
SECRET_DIR = "/run/edy-rdp-selkies-secret"  # <uid>.pw lives here (root-owned dir)
UNIT_FMT = "edy-rdp-selkies@%d.service"
BASIC_USER = "edy"
_PATH_RE = re.compile(r"^/api/websockets(\?[A-Za-z0-9_.=&%~-]{0,256})?\Z")
_PROTO_RE = re.compile(r"^[A-Za-z0-9_.=+/, -]{0,512}\Z")      # no CR, LF or other control bytes
_VER_RE = re.compile(r"^selkies (\d+\.\d+\.\d+)")


class Config:
    def __init__(self, **kw):
        self.key_ttl = 600.0            # seconds a key can START a stream
        self.idle_ttl = 900.0           # seconds a session with no stream and no key activity lives
        self.start_timeout = 45.0
        self.fail_max = 8               # denied attempts per uid ...
        self.fail_window = 60.0         # ... in this window ...
        self.lockout = 60.0             # ... lock the uid out for this long
        self.max_streams_per_uid = 4
        self.max_handles_per_uid = 16
        self.max_keys_per_handle = 4
        self.selkies_bin = "/opt/selkies/bin/selkies"
        self.web_dir = None             # the shipped client; its VERSION must match the server
        self.cpu_quota = "150%"
        self.memory_max = "2G"
        self.admin_group = "sudo"
        self.sock_dir = SOCK_DIR
        self.secret_dir = SECRET_DIR
        self.secret_uid = 0             # the password file must be owned by this uid (root); tests override
        self.__dict__.update(kw)

    @classmethod
    def from_env(cls, env=os.environ):
        def f(name, default):
            try:
                v = float(env.get(name, default))
                return v if v > 0 else float(default)
            except ValueError:
                return float(default)
        return cls(key_ttl=max(30.0, f("EDY_RDP_SELKIES_AUTH_TTL", 600)),
                   idle_ttl=max(60.0, f("EDY_RDP_SELKIES_IDLE_TTL", 900)),
                   selkies_bin=env.get("EDY_RDP_SELKIES_BIN") or "/opt/selkies/bin/selkies",
                   web_dir=env.get("EDY_RDP_SELKIES_WEB") or None,
                   cpu_quota=env.get("EDY_RDP_SELKIES_CPU_QUOTA") or "150%",
                   memory_max=env.get("EDY_RDP_SELKIES_MEMORY_MAX") or "2G",
                   admin_group=env.get("EDY_RDP_ADMIN_GROUP") or "sudo")


# --------------------------------------------------------------------------- helpers

def bridge_identity(pid):
    """(pid, starttime) of a process, or (pid, None) when it is gone/unreadable. The start
    time (field 22 of /proc/<pid>/stat) makes a recycled pid a different identity."""
    try:
        with open("/proc/%d/stat" % pid) as fh:
            return (pid, fh.read().rsplit(")", 1)[1].split()[19])
    except (OSError, IndexError, ValueError):
        return (pid, None)


def peer_of(conn):
    pid, uid, _gid = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                          struct.calcsize("3i")))
    return uid, bridge_identity(pid)


def _ct_eq(a, b):
    """Constant-time equality of two plain values (compared as their repr bytes)."""
    return hmac.compare_digest(repr(a).encode(), repr(b).encode())


def in_group(uid, group):
    import grp
    import pwd
    try:
        pw = pwd.getpwuid(uid)
        g = grp.getgrnam(group)
    except (KeyError, ValueError):
        return False
    return pw.pw_gid == g.gr_gid or pw.pw_name in g.gr_mem


class Systemd:
    """The only place the broker runs a program. Fixed argv, a numeric uid, short timeouts."""

    def __init__(self, cfg):
        self.cfg = cfg

    def _run(self, *argv, timeout=60):
        return subprocess.run(argv, capture_output=True, timeout=timeout, text=True)

    def installed_version(self):
        """Version string of the installed Selkies, or None when it is not installed."""
        b = self.cfg.selkies_bin
        if not (os.path.isfile(b) and os.access(b, os.X_OK)):
            return None
        try:
            out = self._run(b, "--version", timeout=15).stdout
        except (OSError, subprocess.SubprocessError):
            return None
        m = _VER_RE.match(out.strip())
        return m.group(1) if m else None

    def state(self, uid):
        """(active, invocation-id). An inactive or unknown unit has no invocation."""
        try:
            out = self._run("systemctl", "show", "-p", "ActiveState", "-p", "InvocationID", UNIT_FMT % uid,
                            timeout=15).stdout
        except (OSError, subprocess.SubprocessError):
            return False, ""
        kv = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        return kv.get("ActiveState") == "active", kv.get("InvocationID", "")

    def start(self, uid):
        unit = UNIT_FMT % uid
        # runtime limits from .env; the unit file carries the same defaults if this fails
        self._run("systemctl", "set-property", "--runtime", unit,
                  "CPUQuota=" + self.cfg.cpu_quota, "MemoryMax=" + self.cfg.memory_max, timeout=30)
        r = self._run("systemctl", "start", unit, timeout=self.cfg.start_timeout + 15)
        return r.returncode == 0

    def stop(self, uid):
        try:
            self._run("systemctl", "stop", UNIT_FMT % uid, timeout=60)
        except (OSError, subprocess.SubprocessError):
            pass


class Session:
    """One running Selkies desktop (a unit invocation) of one uid."""
    __slots__ = ("uid", "gen", "invocation", "started", "last_active", "public")

    def __init__(self, uid, gen, invocation, now, public):
        self.uid, self.gen, self.invocation = uid, gen, invocation
        self.started = self.last_active = now
        self.public = public


class Stream:
    """A live attach. close() must be safe to call from any thread, repeatedly."""
    def __init__(self, uid, gen, bridge, closer):
        self.uid, self.gen, self.bridge, self._closer = uid, gen, bridge, closer
        self.closed = False

    def close(self):
        if not self.closed:
            self.closed = True
            try:
                self._closer()
            except Exception:           # noqa: BLE001 -- teardown must never raise
                pass


# --------------------------------------------------------------------------- the core

class Broker:
    """All policy, no sockets: every method takes the PEER (uid, bridge) the transport
    layer read from SO_PEERCRED, so every rule is unit-testable."""

    def __init__(self, cfg, sysd=None, now=time.time, secret=None, alive=None, audit_fn=None):
        self.cfg = cfg
        self.sysd = sysd or Systemd(cfg)
        self.now = now
        self._secret = secret or secrets.token_bytes(32)     # in memory only
        self._alive = alive or (lambda bridge: bridge_identity(bridge[0]) == tuple(bridge))
        self._audit_fn = audit_fn or (lambda line: log.info("%s", line))
        self._lock = threading.RLock()
        self._start_locks = collections.defaultdict(threading.Lock)
        self.sessions = {}      # gen -> Session
        self.by_uid = {}        # uid -> gen
        self.handles = {}       # HMAC(handle) -> {"uid", "gen"}
        self.keys = {}          # HMAC(key)    -> {"uid", "hsh", "gen", "bridge", "exp"}
        self.streams = []       # live Stream objects
        self._fails = collections.defaultdict(collections.deque)
        self._locked_until = {}

    # -- primitives ----------------------------------------------------------
    def H(self, value):
        if isinstance(value, str):
            value = value.encode("utf-8", "replace")
        return hmac.new(self._secret, value, hashlib.sha256).hexdigest()

    def _public(self, gen):
        return hmac.new(self._secret, b"public:" + gen.encode(), hashlib.sha256).hexdigest()[:16]

    def audit(self, event, uid, result, **kw):
        # NEVER add a key, handle or password to this line: only uid, a public handle, a
        # bridge pid and fixed words.
        extra = "".join(" %s=%s" % (k, v) for k, v in kw.items())
        self._audit_fn("AUDIT event=%s uid=%s result=%s%s" % (event, uid, result, extra))

    # -- failure accounting --------------------------------------------------
    def _locked(self, uid):
        t = self._locked_until.get(uid)
        if t and t > self.now():
            return True
        self._locked_until.pop(uid, None)
        return False

    def _fail(self, uid, event, **kw):
        with self._lock:
            now = self.now()
            dq = self._fails[uid]
            dq.append(now)
            while dq and dq[0] < now - self.cfg.fail_window:
                dq.popleft()
            if len(dq) >= self.cfg.fail_max:
                self._locked_until[uid] = now + self.cfg.lockout
                dq.clear()
                self.audit("lockout", uid, "locked", seconds=int(self.cfg.lockout))
        self.audit(event, uid, "denied", **kw)
        return dict(DENIED)

    # -- probe ---------------------------------------------------------------
    def client_version(self):
        if not self.cfg.web_dir:
            return None
        try:
            with open(os.path.join(self.cfg.web_dir, "VERSION")) as fh:
                return fh.read().strip() or None
        except OSError:
            return None

    def probe(self, uid):
        ver = self.sysd.installed_version()
        cver = self.client_version()
        reason = None
        if ver is None:
            reason = "not-installed"
        elif cver is None or cver != ver:
            reason = "client-version-mismatch"
        elif ver != PINNED_VERSION:
            reason = "unpinned-version"
        with self._lock:
            gen = self.by_uid.get(uid)
            live = bool(gen and gen in self.sessions)
        return {"ok": True, "installed": ver is not None, "version": ver, "client": cver,
                "pinned": PINNED_VERSION, "usable": reason is None, "reason": reason,
                "ttl": int(self.cfg.key_ttl), "session": live}

    # -- session lifecycle ---------------------------------------------------
    def start(self, uid):
        """Start (idempotently) the caller's own Selkies unit and mint a session handle."""
        pr = self.probe(uid)
        if not pr["usable"]:
            self.audit("start", uid, "unavailable", reason=pr["reason"])
            return {"ok": False, "error": "unavailable", "reason": pr["reason"]}
        with self._start_locks[uid]:
            active, inv = self.sysd.state(uid)
            if not active:
                if not self.sysd.start(uid):
                    self.audit("start", uid, "unavailable", reason="start-failed")
                    return {"ok": False, "error": "unavailable", "reason": "start-failed"}
                active, inv = self.sysd.state(uid)
                if not active or not self._wait_ready(uid):
                    self.sysd.stop(uid)
                    self.audit("start", uid, "unavailable", reason="not-ready")
                    return {"ok": False, "error": "unavailable", "reason": "not-ready"}
            with self._lock:
                gen_old = self.by_uid.get(uid)
                sess = self.sessions.get(gen_old) if gen_old else None
                if sess and sess.invocation != inv:     # the unit restarted: nothing of the old one survives
                    self._end_locked(sess, "restarted")
                    sess = None
                if sess is None:
                    gen = base64.urlsafe_b64encode(os.urandom(12)).decode()
                    sess = Session(uid, gen, inv, self.now(), self._public(gen))
                    self.sessions[gen] = sess
                    self.by_uid[uid] = gen
                handle = secrets.token_urlsafe(32)
                self.handles[self.H(handle)] = {"uid": uid, "gen": sess.gen}
                mine = [h for h, v in self.handles.items() if v["uid"] == uid]
                for h in mine[:-self.cfg.max_handles_per_uid]:
                    self._drop_handle_locked(h)
                sess.last_active = self.now()
            self.audit("start", uid, "ok", pub=sess.public)
            return {"ok": True, "session": handle, "public": sess.public, "ttl": int(self.cfg.key_ttl)}

    def _wait_ready(self, uid):
        path = os.path.join(self.cfg.sock_dir, str(uid), "selkies.sock")
        end = time.time() + self.cfg.start_timeout
        while time.time() < end:
            try:
                if stat.S_ISSOCK(os.lstat(path).st_mode):
                    s = socket.socket(socket.AF_UNIX)
                    s.settimeout(2)
                    try:
                        s.connect(path)
                        return True
                    finally:
                        s.close()
            except OSError:
                pass
            time.sleep(0.4)
        return False

    def stop(self, uid, session=None, public=None, admin=False):
        """End a session: by the secret handle (its owner) or by public handle (owner or admin)."""
        with self._lock:
            sess = None
            if session is not None:
                rec = self.handles.get(self.H(session))
                if rec and rec["uid"] == uid:
                    sess = self.sessions.get(rec["gen"])
            elif public is not None:
                for s in self.sessions.values():
                    if _ct_eq(s.public, public) and (admin or s.uid == uid):
                        sess = s
            if sess is None:
                return self._fail(uid, "stop")
            who = sess.uid
            self._end_locked(sess, "stopped")
        self.sysd.stop(who)
        self.audit("stop", uid, "ok", pub=sess.public)
        return {"ok": True}

    def list(self, uid, admin):
        with self._lock:
            now = self.now()
            rows = []
            for s in self.sessions.values():
                if admin or s.uid == uid:
                    rows.append({"public": s.public, "uid": s.uid, "since": int(s.started),
                                 "streams": sum(1 for x in self.streams if x.gen == s.gen and not x.closed),
                                 "idle": int(now - s.last_active)})
        return {"ok": True, "sessions": rows}

    def _drop_handle_locked(self, hh):
        self.handles.pop(hh, None)
        for kh in [k for k, v in self.keys.items() if v["hsh"] == hh]:
            self.keys.pop(kh, None)

    def _end_locked(self, sess, why):
        """Revoke every handle, key and stream of one session."""
        self.sessions.pop(sess.gen, None)
        if self.by_uid.get(sess.uid) == sess.gen:
            self.by_uid.pop(sess.uid, None)
        for hh in [h for h, v in self.handles.items() if v["gen"] == sess.gen]:
            self._drop_handle_locked(hh)
        for kh in [k for k, v in self.keys.items() if v["gen"] == sess.gen]:
            self.keys.pop(kh, None)
        for st in [s for s in self.streams if s.gen == sess.gen]:
            st.close()
        self.streams = [s for s in self.streams if not s.closed]
        self.audit("session-end", sess.uid, "ok", pub=sess.public, why=why)

    # -- keys ----------------------------------------------------------------
    def _mint_locked(self, uid, hsh, gen, bridge):
        key = secrets.token_urlsafe(32)
        exp = self.now() + self.cfg.key_ttl
        self.keys[self.H(key)] = {"uid": uid, "hsh": hsh, "gen": gen, "bridge": tuple(bridge), "exp": exp}
        mine = [k for k, v in self.keys.items() if v["hsh"] == hsh]
        for k in mine[:-self.cfg.max_keys_per_handle]:
            self.keys.pop(k, None)
        return key, exp

    def issue(self, uid, bridge, session):
        with self._lock:
            if self._locked(uid):
                return dict(DENIED)
            hh = self.H(session if isinstance(session, str) else "")
            rec = self.handles.get(hh)
            sess = self.sessions.get(rec["gen"]) if rec else None
            ok = bool(rec and sess) and _ct_eq(rec["uid"], uid) and _ct_eq(sess.uid, uid)
            if not ok:
                return self._fail(uid, "issue")
            key, exp = self._mint_locked(uid, hh, sess.gen, bridge)
            sess.last_active = self.now()
        self.audit("issue", uid, "ok", pub=sess.public, bridge=bridge[0])
        return {"ok": True, "key": key, "exp": exp, "ttl": int(self.cfg.key_ttl)}

    def _lookup_locked(self, key, uid, bridge, check_exp=True):
        rec = self.keys.get(self.H(key if isinstance(key, str) else ""))
        dummy = {"uid": -1, "hsh": "", "gen": "", "bridge": (-1, None), "exp": 0}
        r = rec or dummy
        ok = rec is not None
        ok &= _ct_eq(r["uid"], uid)
        ok &= _ct_eq(r["bridge"], tuple(bridge))
        if check_exp:
            ok &= r["exp"] > self.now()
        sess = self.sessions.get(r["gen"])
        ok &= sess is not None and sess.uid == uid
        return (r, sess) if ok else (None, None)

    def renew(self, uid, bridge, key):
        with self._lock:
            if self._locked(uid):
                return dict(DENIED)
            rec, sess = self._lookup_locked(key, uid, bridge)
            if rec is None:
                return self._fail(uid, "renew")
            self.keys.pop(self.H(key), None)                    # the old key is revoked
            nkey, exp = self._mint_locked(uid, rec["hsh"], rec["gen"], bridge)
            sess.last_active = self.now()
        self.audit("renew", uid, "ok", pub=sess.public, bridge=bridge[0])
        return {"ok": True, "key": nkey, "exp": exp, "ttl": int(self.cfg.key_ttl)}

    def check_attach(self, uid, bridge, key, path, protocols):
        """The ONLY place a key's expiry is checked. Returns (session, None) or (None, denied)."""
        with self._lock:
            if self._locked(uid):
                return None, dict(DENIED)
            rec, sess = self._lookup_locked(key, uid, bridge)
            if rec is None or not isinstance(path, str) or not _PATH_RE.match(path) \
               or not isinstance(protocols or "", str) or not _PROTO_RE.match(protocols or ""):
                return None, self._fail(uid, "attach")
            if sum(1 for s in self.streams if s.uid == uid and not s.closed) >= self.cfg.max_streams_per_uid:
                return None, self._fail(uid, "attach", why="stream-limit")
            sess.last_active = self.now()
            return sess, None

    def add_stream(self, st):
        with self._lock:
            self.streams.append(st)
        sess = self.sessions.get(st.gen)
        self.audit("attach", st.uid, "ok", pub=sess.public if sess else "-", bridge=st.bridge[0])

    def stream_ended(self, st):
        st.close()
        with self._lock:
            self.streams = [s for s in self.streams if s is not st and not s.closed]
            sess = self.sessions.get(st.gen)
            if sess:
                sess.last_active = self.now()
        self.audit("detach", st.uid, "ok", bridge=st.bridge[0])

    # -- background upkeep ---------------------------------------------------
    def sweep(self):
        """One pass: bridge-exit revocation, expired-key GC, unit-gone and idle reaping."""
        with self._lock:
            bridges = {v["bridge"] for v in self.keys.values()} | {s.bridge for s in self.streams if not s.closed}
        dead = {b for b in bridges if not self._alive(b)}
        with self._lock:
            now = self.now()
            for kh in [k for k, v in self.keys.items() if v["bridge"] in dead or v["exp"] < now - 60]:
                self.keys.pop(kh, None)
            for st in [s for s in self.streams if s.bridge in dead]:
                st.close()
                self.audit("bridge-exit", st.uid, "ok", bridge=st.bridge[0])
            self.streams = [s for s in self.streams if not s.closed]
            sessions = list(self.sessions.values())
        for s in sessions:
            active, inv = self.sysd.state(s.uid)
            with self._lock:
                if s.gen not in self.sessions:
                    continue
                if not active or inv != s.invocation:
                    self._end_locked(s, "unit-gone")
                    continue
                busy = any(x.gen == s.gen and not x.closed for x in self.streams)
                if busy:
                    s.last_active = now
                    continue
                if now - s.last_active < self.cfg.idle_ttl:
                    continue
                self._end_locked(s, "idle")
            self.sysd.stop(s.uid)


# --------------------------------------------------------------------------- transport

def read_frame(sock):
    hdr = _recvn(sock, 4)
    if hdr is None:
        return None
    n, = struct.unpack(">I", hdr)
    if n < 1 or n > MAX_FRAME:
        return None
    body = _recvn(sock, n)
    return None if body is None else (body[0], body[1:])


def _recvn(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


def write_frame(sock, typ, payload):
    sock.sendall(struct.pack(">IB", len(payload) + 1, typ) + payload)


def ctrl(sock, obj):
    write_frame(sock, 0, json.dumps(obj).encode())


def ws_frame(op, payload):
    n = len(payload)
    mask = os.urandom(4)
    if n < 126:
        head = bytes([0x80 | op, 0x80 | n])
    elif n < 65536:
        head = bytes([0x80 | op, 0x80 | 126]) + struct.pack(">H", n)
    else:
        head = bytes([0x80 | op, 0x80 | 127]) + struct.pack(">Q", n)
    if n:
        key = (mask * (n // 4 + 1))[:n]
        payload = (int.from_bytes(payload, "big") ^ int.from_bytes(key, "big")).to_bytes(n, "big")
    return head + mask + payload


def ws_read(sock):
    """One complete WebSocket message from the server: (opcode, payload); None on EOF."""
    msg, first = b"", None
    while True:
        h = _recvn(sock, 2)
        if h is None:
            return None
        fin, op, n = h[0] & 0x80, h[0] & 15, h[1] & 0x7F
        if n == 126:
            n, = struct.unpack(">H", _recvn(sock, 2) or b"\0\0")
        elif n == 127:
            n, = struct.unpack(">Q", _recvn(sock, 8) or b"\0" * 8)
        if n > MAX_FRAME:
            return None
        p = _recvn(sock, n) if n else b""
        if p is None:
            return None
        if op in (1, 2):
            first, msg = op, p
        elif op == 0:
            msg += p
        else:
            return op, p
        if len(msg) > MAX_FRAME:
            return None
        if fin:
            return first, msg


class Server:
    def __init__(self, broker, listener):
        self.b = broker
        self.listener = listener

    def serve_forever(self):
        threading.Thread(target=self._sweeper, daemon=True).start()
        while True:
            try:
                conn, _ = self.listener.accept()
            except InterruptedError:
                continue
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _sweeper(self):
        while True:
            time.sleep(2)
            try:
                self.b.sweep()
            except Exception:                                   # noqa: BLE001
                log.exception("sweep failed")

    def _handle(self, conn):
        try:
            uid, bridge = peer_of(conn)
            conn.settimeout(120)
            while True:
                fr = read_frame(conn)
                if fr is None or fr[0] != 0:
                    return
                try:
                    req = json.loads(fr[1])
                    if not isinstance(req, dict):
                        raise ValueError
                except ValueError:
                    ctrl(conn, dict(DENIED))
                    return
                op = req.get("op")
                if op == "attach":
                    self._attach(conn, uid, bridge, req)
                    return
                ctrl(conn, self._dispatch(op, uid, bridge, req))
        except (OSError, struct.error):
            pass
        except Exception:                                       # noqa: BLE001
            log.exception("request failed")
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _dispatch(self, op, uid, bridge, req):
        b = self.b
        if op == "probe":
            return b.probe(uid)
        if op == "start":
            return b.start(uid)
        if op == "issue":
            return b.issue(uid, bridge, req.get("session"))
        if op == "renew":
            return b.renew(uid, bridge, req.get("key"))
        if op == "stop":
            return b.stop(uid, session=req.get("session")) if "session" in req \
                else b.stop(uid, public=req.get("public"), admin=in_group(uid, b.cfg.admin_group) or uid == 0)
        if op == "list":
            return b.list(uid, in_group(uid, b.cfg.admin_group) or uid == 0)
        return dict(DENIED)

    def _attach(self, conn, uid, bridge, req):
        b = self.b
        sess, denied = b.check_attach(uid, bridge, req.get("key"), req.get("path"), req.get("protocols"))
        if denied:
            ctrl(conn, denied)
            return
        try:
            up = self._upstream(sess, req["path"], req.get("protocols") or "")
        except (OSError, ValueError) as exc:
            b.audit("attach", uid, "upstream-failed", why=type(exc).__name__)
            ctrl(conn, {"ok": False, "error": "unavailable", "reason": "upstream"})
            return
        stop_evt = threading.Event()

        def closer():
            stop_evt.set()
            for s in (up, conn):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        st = Stream(uid, sess.gen, bridge, closer)
        b.add_stream(st)
        try:
            conn.settimeout(None)
            ctrl(conn, {"ok": True})
            t = threading.Thread(target=self._down, args=(up, conn, st), daemon=True)
            t.start()
            self._up(conn, up, st)
            t.join(timeout=2)
        finally:
            b.stream_ended(st)
            for s in (up,):
                try:
                    s.close()
                except OSError:
                    pass

    def _upstream(self, sess, path, protocols):
        cfg = self.b.cfg
        sock_path = os.path.join(cfg.sock_dir, str(sess.uid), "selkies.sock")
        pw = _read_secret(os.path.join(cfg.secret_dir, "%d.pw" % sess.uid), cfg.secret_uid)
        if os.path.islink(sock_path) or not stat.S_ISSOCK(os.lstat(sock_path).st_mode):
            raise ValueError("not a socket")
        up = socket.socket(socket.AF_UNIX)
        up.settimeout(15)
        up.connect(sock_path)
        key = base64.b64encode(os.urandom(16)).decode()
        auth = base64.b64encode((BASIC_USER + ":" + pw).encode()).decode()
        req = ("GET %s HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\nAuthorization: Basic %s\r\n"
               % (path, key, auth))
        if protocols:
            req += "Sec-WebSocket-Protocol: %s\r\n" % protocols
        up.sendall((req + "\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            c = up.recv(1)
            if not c or len(head) > 8192:
                raise ValueError("bad upstream handshake")
            head += c
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise ValueError("upstream refused")
        up.settimeout(None)
        return up

    def _up(self, conn, up, st):                                # browser -> selkies
        while not st.closed:
            fr = read_frame(conn)
            if fr is None:
                return
            typ, p = fr
            if typ in (1, 2):
                up.sendall(ws_frame(typ, p))

    def _down(self, up, conn, st):                              # selkies -> browser
        try:
            while not st.closed:
                m = ws_read(up)
                if m is None:
                    break
                op, p = m
                if op in (1, 2):
                    write_frame(conn, op, p)
                elif op == 9:
                    up.sendall(ws_frame(10, p))
                elif op == 8:
                    break
        except OSError:
            pass
        finally:
            st.close()


def _read_secret(path, owner_uid):
    """The upstream password: a root-owned-directory file, never a symlink, not group/other
    writable. Read at attach so a restarted unit's new password is always the one used."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o022 or st.st_uid != owner_uid:
            raise ValueError("password file has the wrong owner or mode")
        return os.read(fd, 4096).decode().strip()
    finally:
        os.close(fd)


def _listener(path):
    """The systemd-activated socket when LISTEN_FDS says so, else bind PATH (dev/test)."""
    if os.environ.get("LISTEN_PID") == str(os.getpid()) and int(os.environ.get("LISTEN_FDS", "0")) >= 1:
        return socket.socket(fileno=3)
    if os.path.exists(path):
        os.unlink(path)
    s = socket.socket(socket.AF_UNIX)
    s.bind(path)
    os.chmod(path, 0o660)
    s.listen(64)
    return s


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1] if __doc__ else "")
    ap.add_argument("--socket", default="/run/edy-rdp/selkies.sock")
    ap.add_argument("--log-level", default=os.environ.get("EDY_RDP_LOG_LEVEL", "INFO"))
    a = ap.parse_args(argv)
    logging.basicConfig(level=getattr(logging, a.log_level.upper(), logging.INFO),
                        format="%(levelname)s %(name)s %(message)s", stream=sys.stderr)
    cfg = Config.from_env()
    broker = Broker(cfg)
    log.info("selkies broker up: key ttl %ds, idle ttl %ds, selkies %s", cfg.key_ttl, cfg.idle_ttl,
             broker.sysd.installed_version() or "not installed")
    Server(broker, _listener(a.socket)).serve_forever()


if __name__ == "__main__":
    main()
