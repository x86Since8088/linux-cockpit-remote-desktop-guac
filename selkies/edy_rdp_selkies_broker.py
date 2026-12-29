#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
#
# edy_rdp_selkies_broker -- the ROOT broker between a Cockpit bridge and a user's Selkies
# streaming session (the optional "Streaming: Selkies" choice of the Isolated desktop).
# edy-rdp:schema app-profile -- the one-application sessions validate the page's profile against schema/app-profile.json.
#
# Why a broker. cockpit-ws never forwards a browser cookie to the bridge, so a cookie
# cannot be the credential for a backend reached through Cockpit. The credential is a
# short-lived random KEY that lives only in the plugin page's memory, and is checked
# here, by a process that knows WHO is asking: SO_PEERCRED gives the uid and pid of the
# connecting cockpit-bridge, the kernel guarantees both.
#
# What the key binding protects against, and what it does not (docs/SELKIES.md): it keeps
# OTHER UIDS and callers that are not this user's Cockpit bridge out of a session. It does
# NOT separate code running as the SAME uid: any process of that user (and any script in the
# same Cockpit page) can ask for its own session, because it IS that user's own desktop.
#
# What it enforces:
#   * start   -- only a real login uid (see uid_ok): not root, not a system uid, not the
#                relay account, not a nologin/false shell. Same uniform `denied`.
#   * issue   -- authenticated by SO_PEERCRED uid against the session table. The key is
#                secrets.token_urlsafe(32); ONLY HMAC-SHA256(secret, key) is stored,
#                bound to uid + HMAC(session handle) + bridge (pid, starttime) + exp.
#   * renew   -- the old key plus the same bridge; the old key is revoked. issue and renew
#                are rate limited even when they succeed.
#   * attach  -- the key is checked HERE and only here (an expired key never drops a
#                live stream). Comparisons are constant time. EVERY failure answers the
#                one uniform {"ok": false, "error": "denied"}; failures are rate limited
#                per uid, and the lockout answers the same word. The stream slot is
#                reserved under the lock before the upstream connect and re-validated after.
#   * session handles are returned once and stored only as HMAC(secret, handle); the
#     admin surface (list/stop) speaks PUBLIC handles, never the secret one.
#   * the upstream Selkies basic-auth password is read from a root-owned file written at
#     each unit start; it is injected into the upstream handshake and never reaches the
#     browser. The upstream socket's SO_PEERCRED uid must be the session uid (a user cannot
#     swap a socket of another uid into their runtime directory and receive the password).
#   * resources are bounded: per-uid and global connection caps, an absolute deadline for
#     every frame, a size cap per frame, a probe cache and a start throttle.
#   * the HMAC secret is random and in memory: a restart invalidates every key and drops
#     every stream. Audit lines never contain a key, a handle or a password.
#
# Wire format (the plugin page speaks it over a Cockpit `stream` channel to this unix
# socket): frames of  uint32 BE length(type+payload) | uint8 type | payload.
#   type 0 = JSON control message, 1 = WebSocket text message, 2 = WebSocket binary.
# One short connection per issue/renew/start/stop/probe/revoke/list call; one long
# connection per attach (after {"ok": true} the connection carries the WebSocket messages).

import base64
import collections
import grp
import hashlib
import hmac
import json
import logging
import math
import os
import pwd
import re
import secrets
import shutil
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
import urllib.parse

sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "webrtc"))   # the WebRTC transport's shared module (payload/webrtc)
import edy_rdp_webrtc as WR
import edy_rdp_webrtc_plan as WP
import edy_rdp_apps as AP
import edy_rdp_appctl as CT
import edy_rdp_shims as SH
import edy_rdp_companion as C
from edy_rdp_companion import (COMPANION_SUFFIX, COMPANION_FILE, COMPANION_DISABLED_FILE, COMPANION_NAME_RE,  # noqa: F401 -- re-exported
                               COMPANION_GPU_GROUPS, COMPANION_FORBIDDEN_GROUPS, SHARED_NAME, Companions,
                               companion_name_for, read_mapping, write_mapping)

log = logging.getLogger("edy-rdp-selkies-broker")

DENIED = {"ok": False, "error": "denied"}
PINNED_VERSION = "2.3.0"            # the Selkies release deploy.sh --with-selkies installs
MAX_CTRL_FRAME = 64 * 1024          # a JSON request is tiny
MAX_DATA_FRAME = 8 * 1024 * 1024    # clipboard text is the biggest legitimate message
SOCK_DIR = "/run/user"                      # <uid>/edy-rdp-selkies.sock: the user's OWN runtime directory (0700, user-owned)
SOCK_NAME = "edy-rdp-selkies.sock"
SECRET_DIR = "/run/edy-rdp-selkies-secret"  # <uid>.pw lives here (root-owned dir)
STATE_DIR = "/var/lib/edy-rdp-selkies"      # linger-<uid> markers: users whose manager WE started (survives a reboot)
LINGER_DIR = "/var/lib/systemd/linger"      # logind's own linger files (read only, to tell "already lingering")
START_HELPER = "/usr/libexec/edy-rdp/edy-rdp-selkies-start"
SHIM_UNIT = "edy-rdp-selkies-shim@%s.service"  # the ONE-SHOT root unit of the shims' root steps (docs/SHIMS.md); the instance is the tag below
USER_UNIT = "edy-rdp-selkies.service"       # a USER unit, run in the user's own systemd user manager
APP_UNIT = "edy-rdp-selkies-app@%s.service" # the templated sibling for ONE application (docs/APPS.md): instance = the application id
APP_SOCK_FMT = "edy-rdp-selkies-app-%s.sock"
APP_CATALOG_DIR = "/etc/edy-rdp/apps.d"      # the admin catalog: root-owned *.json, read by the broker only when a launch names a catalog id
DEFAULT_MAX_APPS = 4
APP_WM_BINARIES = {"openbox": "openbox", "matchbox": "matchbox-window-manager"}   # the optional host packages behind the non-Selkies window managers
DEFAULT_TASKS_MAX = "16384"
BASIC_USER = "edy"
RELAY_USER = "edy-relay"
# The Session window's Connection profile (schema/session-types.json "connection"): the only values that may reach the start helper. The helper
# maps each to a fixed set of Selkies flags; nothing the page sends is ever put on a command line.
CONNECTIONS = ("adaptive", "lan")
# The Session window's Transport (schema "transport"): the only values that may reach the start helper. webrtc needs the forwarder and a direct client
# (edy_rdp_webrtc_plan.py decides); nothing the page sends is ever put on a command line (the port and address come from the broker itself).
TRANSPORTS = ("websocket", "webrtc")
# Idle timer defaults per desktop type when neither its own setting nor EDY_RDP_SELKIES_IDLE_TTL is set.
# "private" / "personal" are the container desktops of a later phase: nothing uses them yet.
IDLE_TTL_DEFAULTS = {"login": 900.0, "companion": 3600.0, "private": 900.0, "personal": 3600.0}
TIMER_MAX = 604800                           # upper bound (7 days) of any per-session timer, seconds
APP_OPS = ("app-close", "app-kill", "app-restart", "app-log", "app-ls", "app-get", "app-put",
           "app-windows", "app-win-focus", "app-win-close")   # the application bar (act on the caller's own session by sid)
MODES = ("login", "companion")              # desktop modes: the user's own login, or the separate companion account
_PATH_RE = re.compile(r"^/api/websockets(\?[A-Za-z0-9_.=&%~-]{0,256})?\Z")
_SIGNAL_RE = re.compile(r"^/api/webrtc/signaling/(\?[A-Za-z0-9_.=&%~-]{0,256})?\Z")      # the ONE WebSocket a WebRTC desktop has: signalling only
_HOST_RE = re.compile(r"^[0-9.]{7,15}\Z")                                                  # the page's location.hostname as a hint: an IPv4 literal or nothing
_PROTO_RE = re.compile(r"^[A-Za-z0-9_.=+/, -]{0,512}\Z")      # no CR, LF or other control bytes
_CLIENT_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}\Z")             # a page's random, NON-secret id (supersede detection)
SUPERSEDED = {"superseded": True}                                # the control frame sent to the page that lost the desktop
_VER_RE = re.compile(r"^selkies (\d+\.\d+\.\d+)")
_BAD_SHELLS = ("nologin", "false")


def login_defs_range(path="/etc/login.defs"):
    """(UID_MIN, UID_MAX) of this host's ordinary users; the shadow-utils defaults when absent."""
    lo, hi = 1000, 60000
    try:
        with open(path) as fh:
            for line in fh:
                p = line.split()
                if len(p) >= 2 and p[0] == "UID_MIN" and p[1].isdigit():
                    lo = int(p[1])
                elif len(p) >= 2 and p[0] == "UID_MAX" and p[1].isdigit():
                    hi = int(p[1])
    except OSError:
        pass
    return lo, hi


def relay_uid(name=RELAY_USER):
    try:
        return pwd.getpwnam(name).pw_uid
    except KeyError:
        return None


def uid_ok(uid, uid_min, uid_max, relay=None, getpwuid=pwd.getpwuid):
    """The uid policy: a real login account only. Not root, not below UID_MIN or above UID_MAX,
    not the relay account (its primary group is the socket group), no nologin/false shell."""
    if not isinstance(uid, int) or uid == 0 or uid < uid_min or uid > uid_max:
        return False
    if relay is not None and uid == relay:
        return False
    try:
        shell = getpwuid(uid).pw_shell or ""
    except KeyError:
        return False
    base = shell.rsplit("/", 1)[-1]
    return base not in _BAD_SHELLS


_CPU_RE = re.compile(r"^[1-9][0-9]{0,5}%\Z")
_MEM_RE = re.compile(r"^(?:[1-9][0-9]{0,12}[KMGT]?|[1-9][0-9]?%|100%|infinity)\Z")
_TASKS_RE = re.compile(r"^(?:[1-9][0-9]{0,8}|[1-9][0-9]?%|100%|infinity)\Z")
_USER_RE = re.compile(r"^[a-z_][a-z0-9_.-]{0,63}\Z")


def parse_limits(env):
    """(cpu_quota, memory_max, tasks_max, error) from the EDY_RDP_SELKIES_* settings, as the strings
    systemd takes ("" cpu = no quota; "infinity" = no limit). A value that is not exactly one of the
    accepted forms is an ERROR (the setting is named), never silently replaced: the broker refuses to
    start desktops until it is fixed. Unset CPU/memory = no limit; unset tasks = 16384."""
    def get(name, default=""):
        v = env.get(name)
        return default if v is None else v.strip()
    cpu, mem = get("EDY_RDP_SELKIES_CPU_QUOTA"), get("EDY_RDP_SELKIES_MEMORY_MAX")
    tasks = get("EDY_RDP_SELKIES_TASKS_MAX", DEFAULT_TASKS_MAX)
    if cpu and not _CPU_RE.match(cpu):
        return "", "infinity", "infinity", "EDY_RDP_SELKIES_CPU_QUOTA must be empty or N%% (e.g. 400%%), got %r" % cpu[:40]
    if mem and not _MEM_RE.match(mem):
        return "", "infinity", "infinity", "EDY_RDP_SELKIES_MEMORY_MAX must be empty, a size like 8G, a percentage like 50%% or infinity, got %r" % mem[:40]
    if tasks and not _TASKS_RE.match(tasks):
        return "", "infinity", "infinity", "EDY_RDP_SELKIES_TASKS_MAX must be empty, a number, a percentage or infinity, got %r" % tasks[:40]
    return cpu, mem or "infinity", tasks or "infinity", None


class Config:
    def __init__(self, **kw):
        self.key_ttl = 600.0            # seconds a key can START a stream
        self.idle_ttl = 900.0           # seconds a session with no stream and no key activity lives (the fallback)
        self.idle_ttls = {}             # mode -> seconds; a mode not listed uses idle_ttl (from_env fills it per mode)
        self.idle_warn = 300.0          # seconds before cleanup the page is told to warn (clamped to half a mode's timer)
        # Three timers per session. idle_ttls above is the DISCONNECTED timer (no stream attached). The other two default
        # to off (0): INPUT-IDLE (a stream is attached but no keyboard/mouse/gamepad input) and MAX LIFETIME (since start).
        self.input_ttls = {}            # mode -> seconds, 0/absent = off
        self.max_lifes = {}             # mode -> seconds, 0/absent = off
        # Server-side caps on what a session may ask for (0 = no cap). A placeholder for per-user/group policies:
        # Broker.limits_for(uid, mode) is the ONE place that would look a policy up instead (a later phase).
        self.max_disconnected = 0.0
        self.max_input_idle = 0.0
        self.max_lifetime = 0.0
        self.allow_keep_running = True
        self.max_upload = CT.DEFAULT_MAX_UPLOAD   # bytes one file upload to an application's working folder may have (EDY_RDP_SELKIES_MAX_UPLOAD)
        self.max_apps = DEFAULT_MAX_APPS    # one-application sessions per user (EDY_RDP_SELKIES_MAX_APPS); the normal desktops do not count
        self.wr_ttl = 3600.0                # lifetime of a registration with the forwarder; the broker renews it at a third of this while the session lives
        self.wr_max_per_uid = 2             # WebRTC desktops (login + companion) one user may hold ports for
        self.webrtc = None                  # a WP.Planner when the WebRTC transport is configured (EDY_RDP_WEBRTC_LISTEN_ADDRS), else None = WebSocket only
        self.audio_ok = True                # EDY_RDP_SELKIES_AUDIO is not "off": an application's own Sound setting can still turn it off
        self.app_wm = "selkies"             # the window manager of an application with none chosen (EDY_RDP_SELKIES_APP_WM)
        self.app_schema_dir = None          # where app-profile.json lives (None: next to the payload's selkies/ directory)
        self.catalog_dir = APP_CATALOG_DIR
        self.shims_dir = None               # shipped shims (None: shims/ next to the payload's selkies/ directory)
        self.shims_admin_dir = SH.ADMIN_DIR  # /etc/edy-rdp/shims.d: admin shims, root-owned
        self.shims_admin_owner = 0
        self.shim_probe = None              # what `requires`/`lock` look at (None: the real host); tests inject one
        self.shim_timeout = 90.0            # seconds the one-shot root unit may take to apply
        self.shim_runtime_root = SOCK_DIR
        self.which = shutil.which
        self.sessions_file = None       # timer settings of running sessions (no keys, no handles); main() sets the real one
        self.start_timeout = 45.0
        self.fail_max = 8               # denied attempts per uid ...
        self.fail_window = 60.0         # ... in this window ...
        self.lockout = 60.0             # ... lock the uid out for this long
        self.issue_max = 30             # SUCCESSFUL issue+renew per uid ...
        self.issue_window = 60.0        # ... in this window
        self.start_interval = 2.0       # minimum seconds between start requests of one uid
        self.probe_cache = 5.0          # seconds installed_version() is cached
        self.max_streams_per_uid = 8     # 4 before the Applications page: a desktop plus several applications can each be streamed
        self.max_handles_per_uid = 16
        self.max_keys_per_handle = 4
        self.max_conns_per_uid = 16     # open connections (short requests + streams) per uid
        self.max_conns_total = 128
        self.first_byte_timeout = 30.0  # idle wait for the next request on a short connection
        self.frame_deadline = 15.0      # absolute time to receive ONE frame once its first byte arrived
        self.max_requests_per_conn = 8
        self.selkies_bin = "/opt/selkies/bin/selkies"
        self.web_dir = None             # the shipped client; its VERSION must match the server
        self.cpu_quota = ""             # no quota: a desktop that plays games needs the machine
        self.memory_max = "infinity"
        self.tasks_max = DEFAULT_TASKS_MAX
        self.limits_error = None        # set by from_env when a limit setting is garbage
        self.manager_wait = 30.0        # seconds to wait for a user manager after enable-linger
        self.state_dir = STATE_DIR
        self.linger_dir = LINGER_DIR
        self.start_helper = START_HELPER
        self.admin_group = "sudo"
        self.sock_dir = SOCK_DIR
        self.secret_dir = SECRET_DIR
        self.secret_uid = 0             # the password file must be owned by this uid (root); tests override
        self.uid_min, self.uid_max = login_defs_range()
        self.relay_uid = relay_uid()
        self.getpwuid = pwd.getpwuid
        self.getpwnam = pwd.getpwnam
        self.getgrnam = grp.getgrnam
        self.getgrgid = grp.getgrgid
        self.getgrouplist = os.getgrouplist
        self.companions_file = COMPANION_FILE
        self.companions_disabled_file = COMPANION_DISABLED_FILE
        self.accounts_dir = "/var/lib/AccountsService/users"
        self.sshd_config = "/etc/ssh/sshd_config"
        self.sshd_dir = "/etc/ssh/sshd_config.d"
        self.broker_socket = "/run/edy-rdp/selkies.sock"   # main() sets the real one; the companion gets an ACL on it
        self.companion_timeout = 180.0   # seconds the one-shot provisioning unit may take
        self.companion_interval = 5.0   # minimum seconds between companion-enable requests of one uid
        self.forbidden_groups = COMPANION_FORBIDDEN_GROUPS
        self.__dict__.update(kw)

    def ttl_for(self, mode):
        """The idle timer of a desktop mode."""
        return self.idle_ttls.get(mode) or self.idle_ttl

    def input_ttl_for(self, mode):
        return self.input_ttls.get(mode) or 0.0

    def life_for(self, mode):
        return self.max_lifes.get(mode) or 0.0

    def warn_for(self, mode, ttl=None):
        """Seconds before cleanup at which the warning starts; always below the timer (at most half of it)."""
        return min(self.idle_warn, (ttl or self.ttl_for(mode)) / 2.0)

    def uid_ok(self, uid):
        return uid_ok(uid, self.uid_min, self.uid_max, self.relay_uid, self.getpwuid)

    @classmethod
    def from_env(cls, env=os.environ):
        def f(name, default):
            try:
                v = float(env.get(name, default))
                return v if v > 0 else float(default)
            except ValueError:
                return float(default)
        def opt(name):
            """A positive number, or None when unset / not a usable number (then the fallback applies)."""
            try:
                v = float(env.get(name, ""))
                return v if v > 0 else None
            except ValueError:
                return None
        def opt0(name):
            """A number >= 0 (0 = off), or None when unset / unusable. Non-zero values are at least 60 s."""
            try:
                v = float(env.get(name, ""))
            except ValueError:
                return None
            return None if v < 0 else (0.0 if v == 0 else min(max(60.0, v), float(TIMER_MAX)))
        cpu, mem, tasks, err = parse_limits(env)
        generic = opt("EDY_RDP_SELKIES_IDLE_TTL")
        ttls = {}
        # An unset per-type timer falls back to EDY_RDP_SELKIES_IDLE_TTL when that is set, else to the type's default.
        # PRIVATE and PERSONAL are the container desktops of a later phase: parsed now, no effect yet (no such mode).
        for name, default in IDLE_TTL_DEFAULTS.items():
            v = opt("EDY_RDP_SELKIES_IDLE_TTL_" + name.upper())
            ttls[name] = max(60.0, v if v is not None else (generic if generic is not None else default))
        inputs, lifes = {}, {}
        for name in IDLE_TTL_DEFAULTS:
            inputs[name] = opt0("EDY_RDP_SELKIES_INPUT_IDLE_TTL_" + name.upper()) or 0.0
            lifes[name] = opt0("EDY_RDP_SELKIES_MAX_LIFETIME_" + name.upper()) or 0.0
        keep = str(env.get("EDY_RDP_SELKIES_ALLOW_KEEP_RUNNING", "1")).strip().lower() not in ("0", "off", "no", "false")
        try:
            max_apps = max(1, min(32, int(str(env.get("EDY_RDP_SELKIES_MAX_APPS", DEFAULT_MAX_APPS)).strip())))
        except ValueError:
            max_apps = DEFAULT_MAX_APPS
        app_wm = AP.normalise_wm(str(env.get("EDY_RDP_SELKIES_APP_WM", "selkies")).strip()) or "selkies"
        try:
            max_upload = max(1024, min(8 * 1024 ** 3, int(str(env.get("EDY_RDP_SELKIES_MAX_UPLOAD", CT.DEFAULT_MAX_UPLOAD)).strip())))
        except ValueError:
            max_upload = CT.DEFAULT_MAX_UPLOAD
        return cls(max_upload=max_upload, key_ttl=max(30.0, f("EDY_RDP_SELKIES_AUTH_TTL", 600)),
                   idle_ttl=max(60.0, f("EDY_RDP_SELKIES_IDLE_TTL", 900)),
                   input_ttls=inputs, max_lifes=lifes, allow_keep_running=keep, max_apps=max_apps, app_wm=app_wm or "selkies",
                   audio_ok=str(env.get("EDY_RDP_SELKIES_AUDIO", "on")).strip().lower() != "off",
                   max_disconnected=opt0("EDY_RDP_SELKIES_MAX_DISCONNECTED") or 0.0,
                   max_input_idle=opt0("EDY_RDP_SELKIES_MAX_INPUT_IDLE") or 0.0,
                   max_lifetime=opt0("EDY_RDP_SELKIES_MAX_LIFETIME") or 0.0,
                   sessions_file="/run/edy-rdp/selkies-sessions.json",
                   idle_ttls=ttls, idle_warn=max(30.0, f("EDY_RDP_SELKIES_IDLE_WARN", 300)),
                   selkies_bin=env.get("EDY_RDP_SELKIES_BIN") or "/opt/selkies/bin/selkies",
                   web_dir=env.get("EDY_RDP_SELKIES_WEB") or None,
                   cpu_quota=cpu, memory_max=mem, tasks_max=tasks, limits_error=err,
                   start_helper=env.get("EDY_RDP_SELKIES_START") or START_HELPER,
                   webrtc=(lambda p: p if (p.addrs and p.nets) or p.env_file else None)(WP.Planner.from_env(env)),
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


def sock_path(cfg, uid, app=None):
    """The Selkies socket of `uid`: inside that user's own runtime directory. One socket per application instance."""
    return os.path.join(cfg.sock_dir, str(uid), SOCK_NAME if not app else APP_SOCK_FMT % app)


def secret_file(cfg, uid, app=None):
    """The upstream password file of a desktop (<uid>.pw) or of one application instance (<uid>-app-<app>.pw)."""
    return os.path.join(cfg.secret_dir, ("%d.pw" % uid) if not app else ("%d-app-%s.pw" % (uid, app)))


def peercred(sock):
    """(pid, uid) of the process at the OTHER end of a connected AF_UNIX socket."""
    pid, uid, _gid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                          struct.calcsize("3i")))
    return pid, uid


def peer_of(conn):
    pid, uid = peercred(conn)
    return uid, bridge_identity(pid)


def verify_upstream_peer(sock, uid):
    """The socket we just connected to must be served by `uid` (SO_PEERCRED of the listener) and
    its pid must belong to that uid. Otherwise a user could swap in a socket owned by someone
    else (or by root) inside their own runtime directory and be handed the upstream password."""
    pid, puid = peercred(sock)
    if puid != uid:
        raise ValueError("upstream peer uid mismatch")
    try:
        if os.stat("/proc/%d" % pid).st_uid != uid:
            raise ValueError("upstream peer pid not owned by the session uid")
    except OSError:
        raise ValueError("upstream peer pid gone")


PUBLIC_RE = re.compile(r"^[0-9a-f]{16}\Z")      # a session's public id (hex of an HMAC / its persisted copy)


def _ct_eq(a, b):
    """Constant-time equality of two plain values (compared as their repr bytes)."""
    return hmac.compare_digest(repr(a).encode(), repr(b).encode())


def in_group(uid, group):
    import grp
    try:
        pw = pwd.getpwuid(uid)
        g = grp.getgrnam(group)
    except (KeyError, ValueError):
        return False
    return pw.pw_gid == g.gr_gid or pw.pw_name in g.gr_mem


def _read_shim_result(path, owner_uid):
    """What the shim unit left in <tag>.shims.result (the file `edy-rdp-selkies-shim root apply` writes), as
    {"ok", "reason", "shim", "message"} of plain words. A root-only file; a missing, loose or unreadable one is NOT a success:
    it reads as a failure naming `result-missing` / `result-unreadable` as the shim, so the audit line never has an empty shim."""
    def bad(why, msg):
        return {"ok": False, "reason": "failed", "shim": why, "message": msg}
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return bad("result-missing", "the shim unit left no result")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077 or st.st_uid != owner_uid or st.st_size > 4096:
            return bad("result-unreadable", "the shim unit's result file has the wrong owner, mode or size")
        doc = json.loads(os.read(fd, 4097).decode("utf-8"))
    except (OSError, ValueError):
        return bad("result-unreadable", "the shim unit's result is not readable")
    finally:
        os.close(fd)
    if not isinstance(doc, dict):
        return bad("result-unreadable", "the shim unit's result is not a mapping")
    clean = lambda v, n: re.sub(r"[\x00-\x1f\x7f]", " ", v)[:n] if isinstance(v, str) else ""
    if doc.get("ok") is True:
        return {"ok": True, "reason": "", "shim": "", "message": ""}
    reason = doc.get("reason") if doc.get("reason") in ("locked", "unavailable", "failed", "refused") else "failed"
    shim = doc.get("shim") if isinstance(doc.get("shim"), str) and SH.SHIM_ID_RE.match(doc.get("shim")) else ""
    return {"ok": False, "reason": reason, "shim": shim or "unit", "message": clean(doc.get("message"), 300)}


def _selkies_http(cfg, run_uid, method, path, body=None):
    """One small HTTP request to the desktop's OWN Selkies socket with the upstream Basic auth (the same peer check and secret as an attach);
    returns the status code. Used for the one thing the broker asks of the HTTP surface: POST /api/switch (dual mode)."""
    pw = _read_secret(secret_file(cfg, run_uid), cfg.secret_uid)
    sp = sock_path(cfg, run_uid)
    if os.path.islink(sp) or not stat.S_ISSOCK(os.lstat(sp).st_mode):
        raise ValueError("not a socket")
    s = socket.socket(socket.AF_UNIX)
    try:
        s.settimeout(20)
        s.connect(sp)
        verify_upstream_peer(s, run_uid)
        data = json.dumps(body, separators=(",", ":")).encode() if body is not None else b""
        auth = base64.b64encode((BASIC_USER + ":" + pw).encode()).decode()
        s.sendall(("%s %s HTTP/1.1\r\nHost: localhost\r\nAuthorization: Basic %s\r\nContent-Type: application/json\r\nContent-Length: %d\r\n"
                   "Connection: close\r\n\r\n" % (method, path, auth, len(data))).encode() + data)
        head = b""
        while b"\r\n" not in head and len(head) < 8192:
            c = s.recv(1024)
            if not c:
                break
            head += c
        m = re.match(rb"HTTP/1\.[01] (\d{3}) ", head)
        return int(m.group(1)) if m else None
    finally:
        s.close()


class Systemd:
    """The only place the broker runs a program. Fixed argv, a numeric uid, short timeouts."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.shim_failure = {}          # (uid, app) -> the shim unit's refusal {"reason", "shim", "message"}
        self._last = {}                 # uid -> identity of the last answering listener
        self._miss = {}                 # uid -> consecutive missed probes

    def _run(self, *argv, timeout=60, input=None):
        return subprocess.run(argv, capture_output=True, timeout=timeout, text=True, input=input)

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

    # -- the user's own systemd user manager ----------------------------------
    def _name(self, uid):
        """Login name of `uid`, only if it is a plain portable name (it goes into `user@.host`)."""
        n = self.cfg.getpwuid(uid).pw_name
        if not _USER_RE.match(n):
            raise ValueError("unusable login name")
        return n

    def _user_ctl(self, uid, *args, timeout=60):
        """systemctl against the user's OWN manager. `-M <user>@.host` is systemd's supported way for
        root to reach another user's manager (it needs no capability the broker lacks)."""
        return self._run("systemctl", "--user", "-M", "%s@.host" % self._name(uid), *args, timeout=timeout)

    def _helper(self, phase, uid, *extra, input=None):
        r = self._run(self.cfg.start_helper, phase, str(uid), *extra, timeout=30, **({} if input is None else {"input": input}))
        if r.returncode != 0:
            log.warning("start helper %s uid=%d failed rc=%d: %s", phase, uid, r.returncode, (r.stderr or "").strip()[:200])
        return r.returncode == 0

    def _marker(self, uid):
        return os.path.join(self.cfg.state_dir, "linger-%d" % uid)

    def _manager_active(self, uid):
        return self._run("systemctl", "is-active", "--quiet", "user@%d.service" % uid, timeout=15).returncode == 0

    def _ensure_manager(self, uid):
        """The user's manager must be running. If the user has none (no login, no linger), enable linger
        for them FOR THE LIFE OF THE DESKTOP (logind would stop a manager nobody holds a session on) and
        remember that we did, so release_manager undoes exactly that and nothing else."""
        if self._manager_active(uid):
            return True
        if not os.path.exists(os.path.join(self.cfg.linger_dir, self._name(uid))):
            os.makedirs(self.cfg.state_dir, mode=0o700, exist_ok=True)
            with open(self._marker(uid), "w") as fh:        # first: a crash after enable-linger still leaves the marker
                fh.write("1\n")
            if self._run("loginctl", "enable-linger", str(uid), timeout=30).returncode != 0:
                os.unlink(self._marker(uid))
                return False
        end = time.time() + self.cfg.manager_wait
        while time.time() < end:                              # logind starts user@ itself once linger is on
            if self._manager_active(uid):
                return True
            time.sleep(0.5)
        self._run("systemctl", "start", "user@%d.service" % uid, timeout=60)
        return self._manager_active(uid)

    def release_manager(self, uid):
        """Undo what _ensure_manager did: disable the linger WE enabled (which lets logind stop the manager
        when the user has no session). A user who was logged in or lingering already is left exactly as found."""
        m = self._marker(uid)
        if not os.path.exists(m):
            return
        if self._run("loginctl", "disable-linger", str(uid), timeout=30).returncode == 0:
            try:
                os.unlink(m)
            except OSError:
                pass

    def _apps_alive(self, uid):
        """Application ids with a live one-application session of `uid` (from the sockets in its runtime directory)."""
        d = os.path.join(self.cfg.sock_dir, str(uid))
        try:
            names = os.listdir(d)
        except OSError:
            return []
        out = []
        for n in names:
            m = re.match(r"^edy-rdp-selkies-app-([a-z0-9][a-z0-9-]{0,47})\.sock\Z", n)
            if m and self._probe(uid, m.group(1)):
                out.append(m.group(1))
        return out

    def _any_alive(self, uid):
        """The desktop or any application session of `uid` is still answering (the user's manager must stay up for it)."""
        return bool(self._probe(uid)) or bool(self._apps_alive(uid))

    def reconcile(self):
        """At broker start: a marker whose desktop AND applications are gone (reboot, crash) is a linger nobody owns: undo it."""
        try:
            names = os.listdir(self.cfg.state_dir)
        except OSError:
            return
        for n in names:
            m = re.match(r"^linger-([0-9]+)\Z", n)
            if m and not self._any_alive(int(m.group(1))):
                self.release_manager(int(m.group(1)))

    def limits_requested(self):
        """True when the operator set a limit (the shipped defaults are best effort; a set limit is not)."""
        return bool(self.cfg.cpu_quota) or self.cfg.memory_max != "infinity" or self.cfg.tasks_max != DEFAULT_TASKS_MAX

    # -- liveness -----------------------------------------------------------------
    def _probe(self, uid, app=None):
        """Identity "pid:starttime" of the process listening on the user's Selkies socket (of the desktop, or of the one
        application instance `app`), or None. It must be a socket (not a link) whose listener is the session uid (SO_PEERCRED,
        the same rule as every attach)."""
        path = sock_path(self.cfg, uid, app)
        try:
            if os.path.islink(path) or not stat.S_ISSOCK(os.lstat(path).st_mode):
                return None
            s = socket.socket(socket.AF_UNIX)
            s.settimeout(2)
            try:
                s.connect(path)
                verify_upstream_peer(s, uid)
                pid, _ = peercred(s)
            finally:
                s.close()
        except (OSError, ValueError):
            return None
        return "%d:%s" % bridge_identity(pid)

    def state(self, uid, app=None):
        """(active, identity). Cheap and session-free (the sweeper asks every 2 s, and `systemctl -M` would open a
        login session each time): the desktop is alive while its listener answers. One missed answer is not
        the end of a session: three in a row are. `app`: the same for one application instance."""
        k = uid if not app else (uid, app)
        ident = self._probe(uid, app)
        if ident:
            self._last[k] = ident
            self._miss[k] = 0
            return True, ident
        self._miss[k] = self._miss.get(k, 0) + 1
        if self._miss[k] < 3 and k in self._last:
            return True, self._last[k]
        self._last.pop(k, None)
        return False, ""

    # -- start / stop -------------------------------------------------------------
    def shim_tag(self, uid, app=None):
        return "%d" % uid if not app else "%d-app-%s" % (uid, app)

    def _shim_apply(self, uid, app, shims):
        """Hand the root steps of the matching shims to the ONE-SHOT root unit and wait for it. The broker only DECIDES (which shim ids,
        for which uids, app and session): it writes that plan root-only (0600) and starts the unit; the unit re-validates everything
        itself and does the mounting. True when the unit applied it; otherwise the unit's reason is kept in self.shim_failure."""
        tag = self.shim_tag(uid, app)
        plan = {"v": 1, "owner_uid": shims["owner_uid"], "run_uid": uid, "session": "app" if app else "desktop", "app_id": app,
                "app": shims.get("app") or {}, "ids": list(shims["ids"]), "toggles": shims.get("toggles") or {}}
        base = os.path.join(self.cfg.secret_dir, tag)
        for sfx in (".shims.result",):
            try:
                os.unlink(base + sfx)
            except OSError:
                pass
        fd = os.open(base + ".shims.json.new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(plan, fh)
        os.replace(base + ".shims.json.new", base + ".shims.json")
        # NOT `start --wait`: the unit is Type=oneshot with RemainAfterExit, so it stays active after it succeeded and --wait would
        # block until the timeout (systemctl(1)). A plain `start` of a oneshot returns when its ExecStart has finished, 0 on success.
        rc = None
        try:
            rc = self._run("systemctl", "start", SHIM_UNIT % tag, timeout=self.cfg.shim_timeout).returncode
        except (OSError, subprocess.SubprocessError):
            pass
        res = _read_shim_result(base + ".shims.result", self.cfg.secret_uid)
        if rc == 0 and res["ok"]:
            return True
        if res["ok"]:                                    # the unit wrote success but systemctl did not say so: do not trust half an answer
            res = {"ok": False, "reason": "failed", "shim": "unit-status", "message": "systemctl start failed or timed out"}
        self.shim_failure[(uid, app)] = res
        log.warning("the shim unit for %s failed (systemctl rc=%s, shim=%s)", tag, rc, res["shim"])
        return False

    def _shim_stop(self, uid, app=None):
        """Stop the shim unit (its ExecStop undoes the mounts) and drop the plan files. Quiet when there was nothing to undo."""
        tag = self.shim_tag(uid, app)
        base = os.path.join(self.cfg.secret_dir, tag)
        if not (os.path.exists(base + ".shims.json") or os.path.exists(os.path.join(self.cfg.secret_dir, "shim-state", tag + ".json"))):
            return
        try:
            r = self._run("systemctl", "stop", SHIM_UNIT % tag, timeout=self.cfg.shim_timeout)
            if getattr(r, "returncode", 0):
                log.error("stopping the shim unit for %s failed (rc=%s): its mount may still exist and the Steam lock stays held", tag, r.returncode)
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("stopping the shim unit for %s failed: %s", tag, e)
        for sfx in (".shims.json", ".shims.result", ".shims.json.new"):
            try:
                os.unlink(base + sfx)
            except OSError:
                pass

    def start(self, uid, app=None, spec=None):
        """Prepare the password files, make sure the user's manager runs, apply the limits and start the user unit.
        `app` (an application id) starts that one-application instance instead of the desktop; `spec` = {"profile": the
        validated profile as JSON text, "audio": "on"|"off", "wm": "selkies"|"openbox"|"matchbox"}. The profile reaches the
        helper on STDIN, never on a command line."""
        unit = USER_UNIT if not app else APP_UNIT % app
        try:
            if self.cfg.limits_error:
                return False
            if not self._ensure_manager(uid):
                log.warning("the user manager of uid %d did not come up", uid)
                self.stop(uid, app)                  # undo a linger we enabled
                return False
            if app:
                ok = self._helper("prepare-app", uid, app, spec["audio"], spec["wm"], input=spec["profile"])
            else:
                conn = (spec or {}).get("connection", "adaptive")
                if conn not in CONNECTIONS:                  # belt and braces: the broker's own allow-list again before the helper
                    conn = "adaptive"
                if (spec or {}).get("transport") == "webrtc":
                    ok = self._helper("prepare", uid, conn, "webrtc", str(spec["wr_port"]), spec["wr_listen"])
                else:
                    ok = self._helper("prepare", uid, conn)
            if not ok:
                self.stop(uid, app)
                return False
            if spec and spec.get("shims") and spec["shims"].get("ids"):
                self.shim_failure.pop((uid, app), None)
                if not self._shim_apply(uid, app, spec["shims"]):
                    self.stop(uid, app)
                    return False
            lim = ["CPUQuota=" + self.cfg.cpu_quota, "MemoryMax=" + self.cfg.memory_max, "TasksMax=" + self.cfg.tasks_max]
            r = self._user_ctl(uid, "set-property", "--runtime", unit, *lim, timeout=30)
            if r.returncode != 0 and self.limits_requested():
                log.warning("could not apply the configured limits: %s", (r.stderr or "").strip()[:200])
                self.stop(uid, app)
                return False
            self._user_ctl(uid, "reset-failed", unit, timeout=15)
            r = self._user_ctl(uid, "start", unit, timeout=self.cfg.start_timeout + 15)
            if r.returncode != 0:
                log.warning("starting %s failed: %s", unit, (r.stderr or "").strip()[:200])
                self.stop(uid, app)
                return False
            self._miss[uid if not app else (uid, app)] = 0
            return True
        except (OSError, ValueError, subprocess.SubprocessError, KeyError) as e:
            log.warning("start failed: %s", e)
            self.stop(uid, app)
            return False

    def stop(self, uid, app=None):
        """Stop the desktop (or the one application instance `app`) and clean up its files. The user's manager is released
        (linger undone) only when NOTHING else of that user is still running: a desktop and several applications share it."""
        unit = USER_UNIT if not app else APP_UNIT % app
        k = uid if not app else (uid, app)
        try:
            self._user_ctl(uid, "stop", unit, timeout=60)
        except (OSError, ValueError, subprocess.SubprocessError, KeyError):
            pass
        self._last.pop(k, None)
        self._miss.pop(k, None)
        try:
            self._shim_stop(uid, app)                  # the mounts go before the files of the instance
        except OSError:
            pass
        try:
            self._helper("cleanup" if not app else "cleanup-app", uid, *([app] if app else []))
            if not self._any_alive(uid):
                self.release_manager(uid)
        except (OSError, subprocess.SubprocessError):
            pass


TIMER_KEYS = ("disconnected", "input", "lifetime")


def validate_timers(t):
    """The per-session timer request of a page: a dict of {disconnected, input, lifetime: whole seconds, 0 or
    60..TIMER_MAX (0 = use the default)} and {keep: bool}. Returns the cleaned dict, or None when anything is
    unknown or malformed. Never trust the page."""
    if not isinstance(t, dict):
        return None
    out = {}
    for k, v in t.items():
        if k == "keep":
            if not isinstance(v, bool):
                return None
            out[k] = v
        elif k in TIMER_KEYS:
            if isinstance(v, bool) or not isinstance(v, int) or not (v == 0 or 60 <= v <= TIMER_MAX):
                return None
            out[k] = v
        else:
            return None
    return out


TARGET_WHY = {"stopped": "stopped", "logoff": "logoff", "idle": "idle", "input-idle": "idle", "lifetime": "lifetime",
              "unit-gone": "app-exited", "disabled": "stopped", "last-window-closed": "last-window-closed", "dbus-name-lost": "dbus-name-lost"}
WIN_KEY_RE = re.compile(r"^w[0-9a-f]{1,8}-[0-9]{1,9}\Z")     # the window tracker's key (edy_rdp_wintrack)
WIN_MAX = 200
LIFECYCLE_WHY = ("last-window-closed", "dbus-name-lost")      # the launcher's lifecycle shim ended the session (docs/SHIMS.md)
APP_END_REASONS = LIFECYCLE_WHY + ("exited",)                # what the launcher may push with `app-ended` ("exited" = the program ended by itself)
APP_ENDED_MAX, APP_ENDED_WINDOW = 30, 60.0                   # `app-ended` calls per uid per window (failures count too)


def target_closed_event(sess, why, keep=False):
    """The explicit `target-closed` control frame (JSON bytes) for a pop-out whose target session ended. The shape is generic on purpose:
    `target` names what closed ({sid}, and later {sid, win} when the window tracker of design 9.10 reports a destroyed X window), `why` is
    one of app-exited | stopped | idle | lifetime | logoff. A restart of the application never sends it (the session survives)."""
    w = TARGET_WHY.get(why)
    if w is None:                                   # "restarted": a replacement start, not the end of the target
        return None
    ev = {"event": "target-closed", "sid": sess.public, "target": {"sid": sess.public}, "why": w}
    if keep:
        ev["keep"] = True                           # the lifecycle says on_end: keep-popout-with-message
    return json.dumps(ev).encode()


class Session:
    """One running Selkies desktop (a unit invocation) of one owner and mode."""
    __slots__ = ("uid", "gen", "invocation", "started", "last_active", "public", "mode", "run_uid",
                 "last_input", "o_disc", "o_input", "o_life", "keep", "app", "app_name", "app_icon", "shims", "transport", "wr_port", "wr_listen", "wr_client", "wr_adopted")

    def __init__(self, uid, gen, invocation, now, public, mode="login", run_uid=None, app=None, app_name="", app_icon=""):
        # uid = the OWNER (the real user who asked); run_uid = the account the desktop runs as
        # (the same uid in "login" mode, the companion's uid in "companion" mode).
        self.uid, self.gen, self.invocation = uid, gen, invocation
        self.mode = mode
        self.run_uid = uid if run_uid is None else run_uid
        self.started = self.last_active = self.last_input = now
        self.public = public
        self.o_disc = self.o_input = self.o_life = 0     # per-session overrides, seconds; 0 = the mode's default
        self.keep = False                                # Keep Running: idle and disconnected timers do not end it
        self.app, self.app_name, self.app_icon = app, app_name, app_icon   # a one-application session: its id, name and icon (None = the desktop)
        self.shims = []                                  # ids of the shims applied to this session (docs/SHIMS.md)
        self.transport = "websocket"                     # "webrtc": media over UDP through the forwarder; only the signalling is a WebSocket
        self.wr_port, self.wr_listen, self.wr_client = None, None, None   # the WebRTC desktop's UDP port, forwarder address and registered client
        self.wr_adopted = False                          # taken over from a running unit: the forwarder may still hold a registration this broker can renew


class Stream:
    """A stream slot: reserved by check_attach, bound to its closer once the upstream is connected,
    activated after re-validation. close() is safe from any thread, repeatedly; a close that happens
    BEFORE bind() fires the closer as soon as it is bound."""

    def __init__(self, uid, gen, bridge, closer=None, client=None):
        self.uid, self.gen, self.bridge = uid, gen, bridge
        self.host = None                # the attaching page's location.hostname (an IPv4 literal hint; WebRTC availability only)
        self.client = client            # the attaching page's random id (not a secret); None = legacy page
        self._closer = closer
        self.closed = False
        self.active = closer is not None
        self.superseded = False         # a newer attach by ANOTHER page of the same uid+session took the desktop
        self.supersedes = []            # (on the newer stream) the older streams it superseded
        self.notifier = None            # callable that writes the `superseded` control frame to this stream's page
        self.wlock = threading.Lock()   # serialises writes to the page's connection (data frames vs the notice)
        self._notified = False
        self.target_notifier = None     # callable(payload bytes) that writes the `target-closed` control frame to this stream's page
        self.target_event = threading.Event()   # set once the page was told its target is gone (or the stream is being closed)
        self.draining = False           # the upstream is gone: the page's frames are dropped while the broker finds out whether the session ended
        self._lock = threading.Lock()

    def notify_target_closed(self, payload):
        """Tell the page, once, that the session it shows has ended and why (explicit event; a dropped connection never sends it),
        then close the stream. Runs on its own thread with a bound, so a page that does not read cannot hold the broker."""
        def run():
            n = self.target_notifier
            try:
                if n is not None and not self.target_event.is_set():
                    self.target_event.set()
                    n(payload)
            except Exception:           # noqa: BLE001 -- the page may already be gone
                pass
            self.close()
        threading.Thread(target=run, daemon=True).start()
        t = threading.Timer(2.0, self.close)
        t.daemon = True
        t.start()

    def notify_superseded(self):
        """Tell the page, once, that it lost the desktop (best effort; the stream is closed right after)."""
        with self._lock:
            if self._notified or self.notifier is None:
                return
            self._notified = True
            n = self.notifier
        try:
            n()
        except Exception:               # noqa: BLE001 -- the page may already be gone
            pass

    def bind(self, closer):
        with self._lock:
            self._closer = closer
            fire = self.closed
        if fire:
            self._fire(closer)

    def close(self):
        with self._lock:
            if self.closed:
                return
            self.closed = True
            closer = self._closer
        if closer is not None:
            self._fire(closer)

    @staticmethod
    def _fire(closer):
        try:
            closer()
        except Exception:               # noqa: BLE001 -- teardown must never raise
            pass


# --------------------------------------------------------------------------- the core

class Broker:
    """All policy, no sockets: every method takes the PEER (uid, bridge) the transport
    layer read from SO_PEERCRED, so every rule is unit-testable."""

    def __init__(self, cfg, sysd=None, now=time.time, secret=None, alive=None, audit_fn=None, companions=None):
        self.cfg = cfg
        self.sysd = sysd or Systemd(cfg)
        self.companions = companions or Companions(cfg)
        self.now = now
        self._secret = secret or secrets.token_bytes(32)     # in memory only
        self._alive = alive or (lambda bridge: bridge_identity(bridge[0]) == tuple(bridge))
        self._audit_fn = audit_fn or (lambda line: log.info("%s", line))
        self._lock = threading.RLock()
        self._start_locks = collections.defaultdict(threading.Lock)
        self.sessions = {}      # gen -> Session
        self.by_uid = {}        # (owner uid, mode) -> gen: one desktop per user and mode
        self.by_app = {}        # (owner uid, mode, app id) -> gen: one instance of each application per user and mode
        self._win_seen = {}     # public sid -> {window key: record} of the last app-windows answer (for the audit lines)
        self._app_pending = set()   # (uid, mode, app) starts in flight (they count against the per-user cap)
        self._schemas = None
        self.handles = {}       # HMAC(handle) -> {"uid", "gen"}
        self.keys = {}          # HMAC(key)    -> {"uid", "hsh", "gen", "bridge", "exp"}
        self.streams = []       # reserved + live Stream objects
        self._fails = collections.defaultdict(collections.deque)
        self._locked_until = {}
        self._issues = collections.defaultdict(collections.deque)
        self._ended_hits = collections.defaultdict(collections.deque)    # `app-ended` rate limit
        self._last_start = {}
        self._last_companion = {}
        self._probe_cache = None
        self._wr_ports = set()  # UDP ports of the WebRTC desktops: running, starting, being released or quarantined (not reusable)
        self._wr_owner = {}     # port -> the uid it was taken for (the per-user cap)
        self._wr_creds = {}     # port -> (ufrag, pwd) of the latest registration, IN MEMORY ONLY: re-sent when the forwarder lost it
        self._wr_cpwd = {}      # port -> the browser's own ice-pwd (from its SDP answer), in memory only: keys its STUN responses at the forwarder
        self._wr_due = {}       # port -> when the registration is next renewed
        self._wr_quarantine = set()   # ports whose UDP socket outlived its desktop (not yet closed): not handed out again
        self._wr_ctl_lock = threading.Lock()   # one forwarder conversation at a time, so a late release cannot overtake a newer register
        self._wr_checked = 0.0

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

    def _fail(self, uid, event, count=True, **kw):
        """One denial. count=False audits it without feeding the lockout (a failed stop must not
        lock the user out of issue/attach)."""
        if count:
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

    def _issue_rate_ok(self, uid):
        """Sliding window over SUCCESSFUL issue/renew. Caller holds self._lock."""
        now = self.now()
        dq = self._issues[uid]
        while dq and dq[0] < now - self.cfg.issue_window:
            dq.popleft()
        if len(dq) >= self.cfg.issue_max:
            return False
        dq.append(now)
        return True

    # -- probe ---------------------------------------------------------------
    def client_version(self):
        if not self.cfg.web_dir:
            return None
        try:
            with open(os.path.join(self.cfg.web_dir, "VERSION")) as fh:
                return fh.read().strip() or None
        except OSError:
            return None

    def _versions(self):
        """(installed, client), cached for cfg.probe_cache seconds: probe is the one request any
        group member can make for free, and it forks `selkies --version`."""
        now = self.now()
        c = self._probe_cache
        if c and now - c[0] < self.cfg.probe_cache:
            return c[1], c[2]
        ver, cver = self.sysd.installed_version(), self.client_version()
        self._probe_cache = (now, ver, cver)
        return ver, cver

    def probe(self, uid, bridge=None, host=None):
        if not self.cfg.uid_ok(uid):
            return self._fail(uid, "probe", count=False)
        with self._lock:
            ver, cver = self._versions()
        reason = None
        if ver is None:
            reason = "not-installed"
        elif cver is None or cver != ver:
            reason = "client-version-mismatch"
        elif ver != PINNED_VERSION:
            reason = "unpinned-version"
        elif self.cfg.limits_error:
            reason = "bad-limit-settings"
        with self._lock:
            lives = {m: bool(self.by_uid.get((uid, m)) in self.sessions) for m in MODES}
            now = self.now()
            idle = {}
            for m in MODES:
                s = self.sessions.get(self.by_uid.get((uid, m)))
                idle[m] = dict(self._idle_locked(s, now), allow_keep=self.limits_for(uid, m)["allow_keep"]) if s \
                    else self._idle_defaults(uid, m)
            apps = [dict({"app": x.app, "name": x.app_name, "icon": x.app_icon, "mode": x.mode, "public": x.public},
                         **self._idle_locked(x, now)) for x in self.sessions.values() if x.app and x.uid == uid]
        comp = self.companions.active_for(uid)
        wr = self._webrtc_view(uid, bridge, host)
        return {"ok": True, "webrtc": wr, "installed": ver is not None, "version": ver, "client": cver,
                "pinned": PINNED_VERSION, "usable": reason is None, "reason": reason,
                "ttl": int(self.cfg.key_ttl), "session": lives["login"], "sessions": lives,
                "apps": apps, "max_apps": self.cfg.max_apps, "app_wm": self.cfg.app_wm, "app_wms": self.app_wms(),
                "modes": {"login": dict({"available": True, "reason": None}, **idle["login"]),
                          "companion": dict({"available": comp is not None,
                                             "reason": None if comp else "no-companion"}, **idle["companion"])}}

    # -- the WebRTC transport (docs/SELKIES.md, "WebRTC transport") --------------------------------------------------------------
    @staticmethod
    def _host_hint(host):
        """The page's location.hostname as a HINT (an IPv4 literal), or None. It can only make WebRTC unavailable; it never picks an address."""
        return host if isinstance(host, str) and _HOST_RE.match(host) else None

    def _webrtc_plan(self, uid, bridge, host):
        pl = self.cfg.webrtc
        if pl is None:
            return {"ok": False, "reason": "not-configured"}
        if not bridge:
            return {"ok": False, "reason": "no-cockpit-session"}
        return pl.plan(uid, bridge[0], self._host_hint(host))

    def _webrtc_view(self, uid, bridge, host):
        """What the Session window shows: {"available", "reason", "text"}; an unavailable transport says why in plain words."""
        plan = self._webrtc_plan(uid, bridge, host)
        with self._lock:
            full = len(self._wr_ports) >= WR.PORT_MAX - WR.PORT_MIN + 1
        if plan["ok"] and full:
            plan = {"ok": False, "reason": "no-ports"}
        if plan["ok"]:
            return {"available": True, "reason": None, "text": ""}
        return {"available": False, "reason": plan["reason"], "text": WP.REASONS.get(plan["reason"], "")}

    def _wr_take_port(self, uid):
        """(port, None) or (None, reason). Skips a port some process already holds on the host-only address (a squatter) and enforces the per-user cap."""
        pl = self.cfg.webrtc
        with self._lock:
            if sum(1 for u in self._wr_owner.values() if u == uid) >= self.cfg.wr_max_per_uid:
                return None, "user-cap"
            for p in range(WR.PORT_MIN, WR.PORT_MAX + 1):
                if p in self._wr_ports:
                    continue
                if pl is not None and pl.internal_sockets(p):
                    continue                                 # somebody already listens there: never hand it to a desktop
                self._wr_ports.add(p)
                self._wr_owner[p] = uid
                return p, None
        return None, "no-ports"

    def _wr_free_port(self, port):
        """Give a port back: the forwarder is told FIRST and the port stays reserved until it has answered, so a quick re-take cannot be overtaken by a late
        release (and a desktop that starts on it never meets the old registration)."""
        self._wr_release_async(port)

    def _wr_release_async(self, port, settle=False):
        """Tell the forwarder to forget a port, off the caller's thread. The port leaves `_wr_ports` only afterwards. With settle=True it also waits (up to
        6 s) for the UDP socket on the host-only address to be closed (Selkies closes its mux port when it switches mode): one that is not closed puts the
        port in quarantine instead of back in the pool."""
        if port is None:
            return
        def run():
            with self._wr_ctl_lock:
                if self.cfg.webrtc is not None:
                    try:
                        self.cfg.webrtc.ctl({"op": "release", "port": port})
                    except (OSError, ValueError):
                        pass
            held = False
            if settle and self.cfg.webrtc is not None:
                end = time.time() + 6.0
                while time.time() < end:
                    if not self.cfg.webrtc.internal_sockets(port):
                        break
                    time.sleep(0.2)
                else:
                    held = True
            with self._lock:
                self._wr_creds.pop(port, None); self._wr_due.pop(port, None); self._wr_cpwd.pop(port, None)
                if held:
                    self._wr_quarantine.add(port)           # stays reserved; the sweeper lets it go once the socket is gone
                    self.audit("webrtc", 0, "quarantine", port=port)
                else:
                    self._wr_ports.discard(port); self._wr_owner.pop(port, None)
        threading.Thread(target=run, daemon=True).start()

    def _wr_live_locked(self, sess, port):
        """With self._lock held: is `sess` still the desktop that owns WebRTC port `port`?"""
        return self.sessions.get(sess.gen) is sess and sess.transport == "webrtc" and sess.wr_port == port

    def _wr_maintain(self):
        """Called by the sweeper (every 2 s). Keeps every live WebRTC registration alive: renews it at a third of its lifetime and, noticing every
        10 s that the forwarder no longer knows a port (it restarted), registers it again from the credentials kept in memory. A desktop adopted
        after a broker restart has no credentials here: its registration is renewed by port alone (nothing secret is needed for that); one the
        forwarder lost comes back when the page reconnects. Also lets quarantined ports go when their socket is finally closed. Forwarder trouble
        is retried at the next pass, never fatal."""
        pl = self.cfg.webrtc
        if pl is None:
            return
        now = self.now()
        with self._lock:
            for p in [p for p in self._wr_quarantine if not pl.internal_sockets(p)]:
                self._wr_quarantine.discard(p); self._wr_ports.discard(p); self._wr_owner.pop(p, None)
            live = [(x, x.wr_port) for x in self.sessions.values()
                    if x.transport == "webrtc" and x.wr_port is not None and (x.wr_client or x.wr_adopted)]
            check = now - self._wr_checked >= 10.0
            if check:
                self._wr_checked = now
        if not live:
            return
        known = None
        if check:
            try:
                with self._wr_ctl_lock:
                    st = pl.ctl({"op": "status"})
                known = {int(k) for k in (st.get("sessions") or {})} if st.get("ok") else None
            except (OSError, ValueError):
                return
        ttl = self.cfg.wr_ttl
        for sess, port in live:
            lost = known is not None and port not in known
            due = self._wr_due.get(port, 0) <= now
            if not lost and not due:
                continue
            try:
                # one forwarder conversation: a release for this port (the desktop ended or switched) waits for this lock, so it cannot be overtaken
                with self._wr_ctl_lock:
                    with self._lock:
                        if not self._wr_live_locked(sess, port):
                            continue                                    # ended since the list was made: nothing to keep alive
                        listen, client, creds = sess.wr_listen, sess.wr_client, self._wr_creds.get(port)
                    r = pl.ctl({"op": "renew", "port": port, "ttl": ttl}) if not lost else {"ok": False}
                    registered = False
                    if not r.get("ok") and creds is not None and client:
                        r = pl.ctl({"op": "register", "port": port, "listen": listen, "client": client, "ufrag": creds[0], "pwd": creds[1], "ttl": ttl})
                        registered = bool(r.get("ok"))
                        if registered and self._wr_cpwd.get(port):
                            pl.ctl({"op": "cpwd", "port": port, "pwd": self._wr_cpwd[port]})
                        self.audit("webrtc", sess.uid, "re-registered" if registered else "re-register-failed", pub=sess.public, port=port)
                    with self._lock:
                        alive = self._wr_live_locked(sess, port)
                        if alive and r.get("ok"):
                            self._wr_due[port] = now + ttl / 3.0
                    if registered and not alive:
                        pl.ctl({"op": "release", "port": port})
            except (OSError, ValueError):
                continue

    def _wr_reconcile(self):
        """At broker start: the forwarder may hold registrations of desktops this broker no longer has (it was restarted, or a release was lost): release them."""
        pl = self.cfg.webrtc
        if pl is None:
            return
        try:
            with self._wr_ctl_lock:
                st = pl.ctl({"op": "status"})
                if not st.get("ok"):
                    return
                with self._lock:
                    mine = {x.wr_port for x in self.sessions.values() if x.wr_port is not None}
                for k in (st.get("sessions") or {}):
                    if int(k) not in mine:
                        pl.ctl({"op": "release", "port": int(k)})
        except (OSError, ValueError):
            pass

    def _env_file(self, run_uid):
        return os.path.join(self.cfg.secret_dir, "%d.env" % run_uid)

    def _adopt_transport(self, sess):
        """Set a DESKTOP session's transport from what its start helper wrote (<uid>.env, root-owned): the single source, so a session adopted
        after a broker restart agrees with the running Selkies. Anything unreadable or invalid is WebSocket."""
        sess.transport, sess.wr_port, sess.wr_listen, sess.wr_client, sess.wr_adopted = "websocket", None, None, None, False
        if sess.app:
            return
        try:
            st = os.lstat(self._env_file(sess.run_uid))
            if not stat.S_ISREG(st.st_mode) or st.st_uid != self.cfg.secret_uid or st.st_size > 4096:
                return
            with open(self._env_file(sess.run_uid)) as fh:
                kv = dict(m.groups() for m in re.finditer(r'^([A-Z_]+)="([^"\n]*)"$', fh.read(), re.M))
        except OSError:
            return
        port = kv.get("EDY_RDP_SELKIES_WEBRTC_PORT", "")
        ip = kv.get("EDY_RDP_SELKIES_WEBRTC_IP", "")
        if kv.get("EDY_RDP_SELKIES_TRANSPORT") == "webrtc" and port.isdigit() and WR.valid_port(int(port)) and WR.ipv4(ip) is not None and str(WR.ipv4(ip)) == ip:
            sess.transport, sess.wr_port, sess.wr_listen, sess.wr_adopted = "webrtc", int(port), ip, True
            self._wr_ports.add(sess.wr_port); self._wr_owner[sess.wr_port] = sess.uid

    def _set_env_websocket(self, run_uid):
        """After a switch to WebSocket: the env file says so too (a restart of the unit, or an adoption after a broker restart, then agrees)."""
        path = self._env_file(run_uid)
        try:
            with open(path) as fh:
                keep = [l for l in fh.read().splitlines() if not l.startswith(("EDY_RDP_SELKIES_TRANSPORT=", "EDY_RDP_SELKIES_WEBRTC_"))]
            tmp = path + ".new"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
            with os.fdopen(fd, "w") as fh:
                fh.write("\n".join(keep) + "\n")
            os.replace(tmp, path)
            return True
        except OSError:
            return False

    def stream_transport(self, st):
        with self._lock:
            sess = self.sessions.get(st.gen)
            return sess.transport if sess is not None else "websocket"

    def webrtc_register(self, st, text):
        """Called by the broker's relay for every text frame the session's Selkies sends a WebRTC page. When it carries the server's SDP, the ICE
        ufrag and password are registered with the forwarder BEFORE the frame is passed on (so the browser's first check finds them). The
        caller is re-validated every time (its own login session, its client address, the listen address the session started with).
        False = do not pass the frame on and close the stream; the page then offers WebSocket. Never logs the password or an address."""
        ice = WP.sdp_ice(text)
        if ice is None:
            return True
        with self._lock:
            sess = self.sessions.get(st.gen)
            if sess is None or sess.transport != "webrtc" or sess.uid != st.uid:
                return True
            port, listen, old_client = sess.wr_port, sess.wr_listen, sess.wr_client
        plan = self._webrtc_plan(st.uid, st.bridge, st.host)
        if not plan["ok"] or plan["listen"] != listen:
            self.audit("webrtc", st.uid, "refused", pub=sess.public, reason=plan.get("reason", "address-changed"))
            return False
        # WHO holds the mux port on the host-only address must be this desktop's own Selkies: a local user who bound the port first (or a socket that
        # outlived a switch) would otherwise be handed the forwarder's traffic. No socket there at all means Selkies could not bind it: refused too, visibly.
        owners = self.cfg.webrtc.internal_sockets(port)
        if not owners or any(u != sess.run_uid for u in owners):
            self.audit("webrtc", st.uid, "refused", pub=sess.public, reason="mux-owner" if owners else "mux-unbound", port=port)
            return False
        ttl = self.cfg.wr_ttl
        req = {"op": "register", "port": port, "listen": listen, "client": plan["client"], "ufrag": ice[0], "pwd": ice[1], "ttl": ttl}
        try:
            with self._wr_ctl_lock:
                # the checks above took time: the desktop may have ended or switched meanwhile, and its release may already have run
                with self._lock:
                    if not self._wr_live_locked(sess, port):
                        return False
                if old_client is not None and old_client != plan["client"]:
                    self.cfg.webrtc.ctl({"op": "release", "port": port})        # a different client now: the old registration and its flows go
                r = self.cfg.webrtc.ctl(req)
                if not r.get("ok") and r.get("error") == "conflict":
                    # the broker is the only registrant of this port, so a conflict is a STALE registration (a lost release, a restarted broker): replace it
                    self.cfg.webrtc.ctl({"op": "release", "port": port})
                    r = self.cfg.webrtc.ctl(req)
                if r.get("ok"):
                    with self._lock:
                        alive = self._wr_live_locked(sess, port)
                        if alive:
                            sess.wr_client, sess.wr_adopted = plan["client"], False
                            self._wr_creds[port] = (ice[0], ice[1])
                            self._wr_due[port] = self.now() + ttl / 3.0
                    if not alive:                                # ended while we were registering: take it back
                        self.cfg.webrtc.ctl({"op": "release", "port": port})
                        return False
        except (OSError, ValueError):
            self.audit("webrtc", st.uid, "refused", pub=sess.public, reason="forwarder-down")
            return False
        if not r.get("ok"):
            self.audit("webrtc", st.uid, "refused", pub=sess.public, reason="register-" + str(r.get("error", "failed"))[:24])
            return False
        self.audit("webrtc", st.uid, "ok", pub=sess.public, port=port)
        return True

    def webrtc_client_pwd(self, st, text):
        """A text frame the BROWSER sent on a WebRTC desktop's signalling stream. When it is the SDP answer, its ice-pwd is the key of the browser's STUN success
        responses (the answers to the checks Selkies sends: measured, the connection dies if the relay drops them), so the forwarder is given it. Memory only,
        never logged; a frame that is not an SDP is ignored."""
        ice = WP.sdp_ice(text)
        if ice is None or self.cfg.webrtc is None:
            return
        with self._lock:
            sess = self.sessions.get(st.gen)
            if sess is None or sess.transport != "webrtc" or sess.uid != st.uid or sess.wr_port is None:
                return
            port = sess.wr_port
        try:
            with self._wr_ctl_lock:
                r = self.cfg.webrtc.ctl({"op": "cpwd", "port": port, "pwd": ice[1]})
                if r.get("ok"):
                    with self._lock:                             # still under the forwarder lock: a release (and its clean-up) comes after
                        if self._wr_live_locked(sess, port):
                            self._wr_cpwd[port] = ice[1]
        except (OSError, ValueError):
            return

    def switch_transport(self, uid, public):
        """The user's own WebRTC desktop -> WebSocket WITHOUT ending it (Selkies dual mode, POST /api/switch on the session's own socket). The
        desktop, its applications and its login session are untouched; only the stream is renegotiated. Anything that fails changes nothing."""
        if not self.cfg.uid_ok(uid):
            return self._fail(uid, "switch-transport", why="uid-policy")
        if not isinstance(public, str) or not PUBLIC_RE.match(public):
            return self._fail(uid, "switch-transport", count=False, why="bad-request")
        with self._lock:
            if self._locked(uid):
                return dict(DENIED)
            sess = None
            for x in self.sessions.values():
                if not x.app and x.uid == uid and _ct_eq(x.public, public):
                    sess = x
            if sess is None:
                return {"ok": False, "error": "unavailable", "reason": "not-running"}
            if sess.transport != "webrtc":
                return {"ok": True, "transport": "websocket", "changed": False}
            run_uid, port = sess.run_uid, sess.wr_port
        try:
            code = _selkies_http(self.cfg, run_uid, "POST", "/api/switch", {"mode": "websockets"})
        except (OSError, ValueError):
            code = None
        if code != 200:
            self.audit("switch-transport", uid, "failed", pub=sess.public, code=code)
            return {"ok": False, "error": "unavailable", "reason": "switch-failed"}
        with self._lock:
            if self.sessions.get(sess.gen) is not sess:
                return {"ok": False, "error": "unavailable", "reason": "not-running"}
            sess.transport, sess.wr_client, sess.wr_adopted = "websocket", None, False
            sess.wr_port, sess.wr_listen = None, None
            sess.last_input = self.now()                 # the no-input timer applies again from NOW: input over WebRTC was never visible here
            for st in self.streams:                      # the page's signalling stream ends; it reconnects over the WebSocket
                if st.gen == sess.gen:
                    st.close()
        self._set_env_websocket(run_uid)
        self._wr_release_async(port, settle=True)      # the port is reusable only once Selkies has CLOSED its mux socket (else: quarantine)
        self.audit("switch-transport", uid, "ok", pub=sess.public)
        return {"ok": True, "transport": "websocket", "changed": True}

    # -- session lifecycle ---------------------------------------------------
    # -- one-application sessions (docs/APPS.md) ---------------------------------------------------------------
    def schemas(self):
        if self._schemas is None:
            self._schemas = AP.Schemas(self.cfg.app_schema_dir)
        return self._schemas

    def _profile_for(self, profile, catalog):
        """(validated profile, None) or (None, reason word). The page's JSON is validated here against app-profile.json
        (never trusted); an administrator's catalog entry is read from the root-owned catalog directory by id."""
        try:
            sch = self.schemas()
        except (OSError, ValueError, KeyError):
            log.warning("app-profile.json could not be loaded")
            return None, "no-schema"
        if catalog is not None:
            if profile is not None or not isinstance(catalog, str) or not AP.APP_ID_RE.match(catalog):
                return None, "bad-profile"
            prof = AP.load_catalog(self.cfg.catalog_dir, sch, self.cfg.secret_uid).get(catalog)
            return (prof, None) if prof else (None, "unknown-catalog-app")
        prof, err = AP.validate_profile(profile, sch)
        if prof is None:
            return None, "bad-profile"
        bad = self._bad_shim_toggles(prof)
        return (None, "bad-shim") if bad else (prof, None)

    def _bad_shim_toggles(self, prof):
        """The per-application shim choices of a profile (schema/app-profile.json `shims`): every key must name a LOADED shim that
        allows a user toggle (`user_toggle`). Returns the offending ids (empty list = fine). Checked wherever a page profile is accepted."""
        want = prof.get("shims") or {}
        if not want:
            return []
        try:
            _sch, loaded = self.shim_loaded()
        except (OSError, ValueError, KeyError):
            return sorted(want)                              # cannot tell: refuse the choice rather than store an unchecked one
        return sorted(i for i in want if i not in loaded.shims or not loaded.shims[i].get("user_toggle"))

    # -- shims (docs/SHIMS.md): the broker only validates and DECIDES; the root steps run in edy-rdp-selkies-shim@.service ---------
    def shim_loaded(self):
        """(schemas, Loaded) of the shipped and admin shims, read fresh (a dozen small files)."""
        sch = SH.ShimSchemas(self.cfg.app_schema_dir)
        return sch, SH.load_shims(sch, self.cfg.shims_dir, self.cfg.shims_admin_dir, self.cfg.shims_admin_owner)

    def _shim_ctx(self, uid, mode, session, prof):
        """The Ctx for (owner uid, mode, session, profile): the run-as account is the companion's when the mode says so."""
        run_uid = uid
        if mode == "companion":
            comp = self.companions.active_for(uid)
            run_uid = comp[0] if comp else uid
        ctx = SH.Ctx.build(uid, run_uid, session, prof["id"] if prof else None, prof, self.cfg.getpwuid, self.cfg.shim_runtime_root)
        ctx.runs_in = mode
        return ctx

    def _shim_plan(self, uid, mode, prof, with_lock=True):
        """{"entries": [public dict per matching shim], "on": [ids that apply], "root": [ids with root steps], "locked": entry|None,
        "ctx": ctx}; or None when the engine cannot run here (no PyYAML, no schema): then no shim applies and the session still starts
        the way the start script decides (it fails closed on its own)."""
        try:
            sch, loaded = self.shim_loaded()
            ctx = self._shim_ctx(uid, mode, "app" if prof else "desktop", prof)
            probe = self.cfg.shim_probe or SH.Probe(holds_dir=os.path.join(self.cfg.secret_dir, "shim-holds"), trusted_uid=self.cfg.secret_uid)
            ents = SH.select(loaded.shims, ctx, (prof or {}).get("shims") or {}, probe, with_lock=with_lock)
        except (OSError, ValueError, KeyError, SH.ShimError) as e:
            log.warning("shims could not be evaluated: %s", e)
            return None
        on = [e for e in ents if e["state"] == "on"]
        return {"entries": [SH.public_entry(e) for e in ents], "on": [e["id"] for e in on], "root": [e["id"] for e in on if e["root"]],
                "locked": next((e for e in ents if e["state"] == "locked"), None), "ctx": ctx}

    def shims_for(self, uid, mode, profile=None, catalog=None):
        """The editor's list: the shims matching an application profile (the page's JSON, validated here) and its mode, each with its state
        and, when it is not available, why. With no profile: the shims of the plain desktop of `mode`."""
        if not self.cfg.uid_ok(uid):
            return self._fail(uid, "shims", count=False, why="uid-policy")
        prof = None
        if profile is not None or catalog is not None:
            prof, why = self._profile_for(profile, catalog)
            if prof is None:
                return {"ok": False, "error": "invalid", "reason": why}
            mode = prof["runs_in"]
        if mode not in MODES:
            return {"ok": True, "shims": []}               # a container (or no mode): the shims of the host sessions do not apply
        plan = self._shim_plan(uid, mode, prof)
        if plan is None:
            return {"ok": True, "shims": [], "engine": False}
        return {"ok": True, "shims": plan["entries"], "engine": True}

    def shims_report(self, uid):
        """Every loaded shim, its source file and validation result: the Dependencies / Self Tests view."""
        if not self.cfg.uid_ok(uid):
            return self._fail(uid, "shims-report", count=False, why="uid-policy")
        try:
            sch, loaded = self.shim_loaded()
        except (OSError, ValueError, KeyError) as e:
            return {"ok": True, "engine": False, "error": type(e).__name__, "yaml": SH.yaml is not None, "files": []}
        files = [{"file": r["file"], "source": r["source"], "id": r["id"], "ok": r["ok"], "error": r["error"], "overrides": r["overrides"]}
                 for r in loaded.report]
        return {"ok": True, "engine": True, "yaml": SH.yaml is not None, "files": files,
                "shims": [{"id": i, "title": d["title"], "source": d["x-source"], "user_toggle": bool(d.get("user_toggle"))}
                          for i, d in sorted(loaded.shims.items())]}

    def wm_available(self, wm):
        b = APP_WM_BINARIES.get(wm)
        return b is None or self.cfg.which(b) is not None       # "selkies" is built into Selkies itself

    def app_wms(self):
        return {w: {"available": self.wm_available(w), "binary": APP_WM_BINARIES.get(w)} for w in AP.WMS}

    def _wm_for(self, prof):
        wm = AP.normalise_wm(prof.get("wm", "")) or self.cfg.app_wm
        return wm if self.wm_available(wm) else "selkies"        # a window manager that is not installed: Selkies' own

    def _state(self, run_uid, app=None):
        return self.sysd.state(run_uid, app=app) if app else self.sysd.state(run_uid)

    def _stop_unit(self, run_uid, app=None):
        if app:
            self.sysd.stop(run_uid, app=app)
        else:
            self.sysd.stop(run_uid)

    def start(self, uid, mode=None, timers=None, profile=None, catalog=None, connection=None, transport=None, host=None, bridge=None):
        """Start (idempotently) the caller's own Selkies unit and mint a session handle. mode "login" runs it as
        the caller; "companion" runs it as the caller's mapped companion account (one desktop per user and mode).
        With `profile` (the page's full application profile, validated here) or `catalog` (the id of an administrator's
        catalog entry) it starts that ONE application alone instead (one instance per user, mode and application, at most
        cfg.max_apps applications per user); the mode defaults to the profile's runs_in and must equal it."""
        if connection is None:
            connection = "adaptive"
        if not isinstance(connection, str) or connection not in CONNECTIONS:     # allow-list: only these names ever reach the helper
            self.audit("start", uid, "invalid", reason="bad-connection")
            return {"ok": False, "error": "invalid", "reason": "bad-connection"}
        if transport is None:
            transport = "websocket"
        if not isinstance(transport, str) or transport not in TRANSPORTS:      # allow-list, like the connection profile
            self.audit("start", uid, "invalid", reason="bad-transport")
            return {"ok": False, "error": "invalid", "reason": "bad-transport"}
        prof = None
        if profile is not None or catalog is not None:
            transport = "websocket"                                          # an application alone is WebSocket only
            if not self.cfg.uid_ok(uid):
                return self._fail(uid, "start", why="uid-policy")
            prof, why = self._profile_for(profile, catalog)
            if prof is None:
                self.audit("start", uid, "invalid", reason=why)
                return {"ok": False, "error": "invalid", "reason": why}
            if prof["runs_in"] == "container":
                self.audit("start", uid, "unavailable", reason="containers-unsupported", app=prof["id"])
                return {"ok": False, "error": "unavailable", "reason": "containers-unsupported"}
            if mode is None:
                mode = prof["runs_in"]
            elif mode != prof["runs_in"]:
                return {"ok": False, "error": "invalid", "reason": "mode-mismatch"}
        if mode is None:
            mode = "login"
        if mode not in MODES:
            return self._fail(uid, "start", why="mode")
        req_timers = None
        if timers is None and prof is not None:
            timers = AP.profile_timers(prof)
        if timers is not None:
            req_timers = validate_timers(timers)
            if req_timers is None:
                return {"ok": False, "error": "invalid", "reason": "bad-timers"}
        if prof is None:
            return self._start(uid, mode, req_timers, None, connection, transport, host, bridge)
        key = (uid, mode, prof["id"])
        with self._lock:
            mine = {k for k in self.by_app if k[0] == uid} | {k for k in self._app_pending if k[0] == uid}
            if key not in mine and len(mine) >= self.cfg.max_apps:
                self.audit("start", uid, "unavailable", reason="too-many-apps", app=prof["id"])
                return {"ok": False, "error": "unavailable", "reason": "too-many-apps", "max": self.cfg.max_apps}
            self._app_pending.add(key)
        try:
            return self._start(uid, mode, req_timers, prof, connection)
        finally:
            with self._lock:
                self._app_pending.discard(key)

    def _session_by_public_locked(self, uid, public, mode=None, app=None):
        """The caller's OWN application session with this public id (stable across a broker restart), or None. The id is the
        instance key of the attach protocol: a later multi-instance change only has to change how sessions are keyed, not this."""
        for x in self.sessions.values():
            if x.app and x.uid == uid and _ct_eq(x.public, public) and (mode is None or x.mode == mode) and (app is None or x.app == app):
                return x
        return None

    def resume(self, uid, mode, app, public=None):
        """A fresh session handle for the caller's own RUNNING application session (the page lost its handle: a reload, another
        window, the Active Sessions list). Never starts anything. With `public` (the session id a pop-out carries as sid=) it is
        EXACTLY that session, owner-checked by uid; mode and app, when given, must match it. A missing, ended or foreign id is
        "not-running" (no oracle for other users' ids)."""
        if not self.cfg.uid_ok(uid):
            return self._fail(uid, "resume", why="uid-policy")
        if public is not None:
            if not isinstance(public, str) or not PUBLIC_RE.match(public) \
                    or (mode is not None and mode not in MODES) or (app is not None and not (isinstance(app, str) and AP.APP_ID_RE.match(app))):
                return self._fail(uid, "resume", count=False, why="bad-request")
        elif mode not in MODES or not isinstance(app, str) or not AP.APP_ID_RE.match(app):
            return self._fail(uid, "resume", count=False, why="bad-request")
        with self._lock:
            if self._locked(uid):
                return dict(DENIED)
            if public is not None:
                sess = self._session_by_public_locked(uid, public, mode, app)
            else:
                sess = self.sessions.get(self.by_app.get((uid, mode, app)))
            if sess is None:
                self.audit("resume", uid, "unavailable", app=app or "-")
                return {"ok": False, "error": "unavailable", "reason": "not-running"}
            mode, app = sess.mode, sess.app
            handle = secrets.token_urlsafe(32)
            self.handles[self.H(handle)] = {"uid": uid, "gen": sess.gen}
            mine = [h for h, v in self.handles.items() if v["uid"] == uid]
            for h in mine[:-self.cfg.max_handles_per_uid]:
                self._drop_handle_locked(h)
            sess.last_active = self.now()
            view = self._idle_locked(sess, self.now())
        self.audit("resume", uid, "ok", pub=sess.public, mode=mode)
        return {"ok": True, "session": handle, "public": sess.public, "ttl": int(self.cfg.key_ttl), "mode": mode,
                "timers": view, "clamped": [], "app": app, "app_name": sess.app_name}

    def _start(self, uid, mode, req_timers, prof, connection="adaptive", transport="websocket", host=None, bridge=None):
        """The start itself is `_start_inner`; this wrapper is what guarantees a WebRTC port taken for it is given back on EVERY path that does not end
        with a session that owns it (a refusal, a failed start, an exception): 64 refused starts must never disable WebRTC for everybody."""
        box = {"port": None, "bound": False}
        try:
            return self._start_inner(uid, mode, req_timers, prof, connection, transport, host, bridge, box)
        finally:
            if box["port"] is not None and not box["bound"]:
                self._wr_free_port(box["port"])

    def _start_inner(self, uid, mode, req_timers, prof, connection, transport, host, bridge, box):
        app_id = prof["id"] if prof else None
        if not self.cfg.uid_ok(uid):
            return self._fail(uid, "start", why="uid-policy")
        run_uid = uid
        if mode == "companion":
            comp = self.companions.active_for(uid)
            if comp is None:
                self.audit("start", uid, "unavailable", reason="no-companion", mode=mode)
                return {"ok": False, "error": "unavailable", "reason": "no-companion"}
            run_uid = comp[0]
        tkey = (uid, mode) if not app_id else (uid, mode, app_id)
        with self._lock:
            if self._locked(uid):
                return dict(DENIED)
            last = self._last_start.get(tkey)
            if last is not None and self.now() - last < self.cfg.start_interval:
                self.audit("start", uid, "unavailable", reason="throttled")
                return {"ok": False, "error": "unavailable", "reason": "throttled"}
            self._last_start[tkey] = self.now()
        pr = self.probe(uid)
        if not pr.get("usable"):
            self.audit("start", uid, "unavailable", reason=pr.get("reason"))
            return {"ok": False, "error": "unavailable", "reason": pr.get("reason")}
        wr_port = box["port"]
        with self._start_locks[run_uid]:
            active, inv = self._state(run_uid, app_id)
            plan = self._shim_plan(uid, mode, prof, with_lock=not active)
            if not active:
                wr = None
                if plan and plan["locked"]:                       # one profile in use elsewhere (Steam in the login AND the Separate account)
                    lk = plan["locked"]
                    self.audit("start", uid, "unavailable", reason="shim-locked", shim=lk["id"])
                    return {"ok": False, "error": "unavailable", "reason": "shim-locked", "shim": lk["id"], "message": lk["reason"]}
                if transport == "webrtc" and not app_id:
                    wp = self._webrtc_plan(uid, bridge, host)                # the caller must be a direct client, the address one of ours
                    if not wp["ok"]:
                        self.audit("start", uid, "unavailable", reason="webrtc-" + wp["reason"])
                        return {"ok": False, "error": "unavailable", "reason": "webrtc-" + wp["reason"], "message": WP.REASONS.get(wp["reason"], "")}
                    wr_port, why_not = self._wr_take_port(uid)
                    if wr_port is None:
                        self.audit("start", uid, "unavailable", reason="webrtc-" + why_not)
                        return {"ok": False, "error": "unavailable", "reason": "webrtc-" + why_not, "message": WP.REASONS.get(why_not, "")}
                    box["port"] = wr_port
                    wr = {"transport": "webrtc", "wr_port": wr_port, "wr_listen": wp["listen"]}
                if mode == "companion":
                    self.companions.grant_broker_access(run_uid)   # so its Log off button can reach us
                shims_spec = None
                if plan and plan["root"]:
                    shims_spec = {"ids": plan["root"], "owner_uid": uid, "app": plan["ctx"].app, "toggles": (prof or {}).get("shims") or {}}
                if app_id:
                    sess_cfg = prof.get("session") or {}
                    spec = {"profile": json.dumps(prof, separators=(",", ":")), "wm": self._wm_for(prof),
                            "audio": "on" if sess_cfg.get("audio", True) and self.cfg.audio_ok else "off"}
                    if shims_spec:
                        spec["shims"] = shims_spec
                    started = self.sysd.start(run_uid, app=app_id, spec=spec)
                elif shims_spec:
                    started = self.sysd.start(run_uid, spec=dict({"shims": shims_spec, "connection": connection}, **(wr or {})))
                else:
                    started = self.sysd.start(run_uid, spec=dict({"connection": connection}, **(wr or {})))
                if not started:
                    why = getattr(self.sysd, "shim_failure", {}).pop((run_uid, app_id), None)
                    if why:
                        self.audit("start", uid, "unavailable", reason="shim-" + why["reason"], shim=why["shim"])
                        return {"ok": False, "error": "unavailable", "reason": "shim-" + why["reason"], "shim": why["shim"], "message": why["message"]}
                    self.audit("start", uid, "unavailable", reason="start-failed")
                    return {"ok": False, "error": "unavailable", "reason": "start-failed"}
                ready = self._wait_ready(run_uid, app_id) if app_id else self._wait_ready(run_uid)   # the socket first: state() is "the listener answers"
                active, inv = self._state(run_uid, app_id)
                if not ready or not active:
                    self._stop_unit(run_uid, app_id)
                    self.audit("start", uid, "unavailable", reason="not-ready")
                    return {"ok": False, "error": "unavailable", "reason": "not-ready"}
            with self._lock:
                gen_old = self.by_uid.get((uid, mode)) if not app_id else self.by_app.get((uid, mode, app_id))
                sess = self.sessions.get(gen_old) if gen_old else None
                if sess and sess.invocation != inv:     # the unit restarted: nothing of the old one survives
                    self._end_locked(sess, "restarted")
                    sess = None
                if sess is None:
                    gen = base64.urlsafe_b64encode(os.urandom(12)).decode()
                    sess = Session(uid, gen, inv, self.now(), self._public(gen), mode, run_uid,
                                   app=app_id, app_name=prof["name"] if prof else "", app_icon=prof.get("icon", "") if prof else "")
                    sess.shims = list(plan["on"]) if plan else []
                    self._adopt_transport(sess)                 # from what the start helper wrote: also right for a unit started before this broker
                    box["bound"] = sess.wr_port is not None and sess.wr_port == box["port"]
                    if box["bound"]:
                        sess.wr_adopted = False                  # a desktop this start made: there is nothing to renew before its first registration
                    self.sessions[gen] = sess
                    if app_id:
                        self.by_app[(uid, mode, app_id)] = gen
                    else:
                        self.by_uid[(uid, mode)] = gen
                handle = secrets.token_urlsafe(32)
                self.handles[self.H(handle)] = {"uid": uid, "gen": sess.gen}
                mine = [h for h, v in self.handles.items() if v["uid"] == uid]
                for h in mine[:-self.cfg.max_handles_per_uid]:
                    self._drop_handle_locked(h)
                sess.last_active = self.now()
                clamped = self._apply_timers_locked(sess, req_timers) if req_timers is not None else []
                self._persist_locked()
                view = self._idle_locked(sess, self.now())
            self.audit("start", uid, "ok", pub=sess.public, mode=mode, **({"app": app_id} if app_id else {}))
            out = {"ok": True, "session": handle, "public": sess.public, "ttl": int(self.cfg.key_ttl), "mode": mode,
                   "timers": view, "clamped": clamped}
            if app_id:
                out["app"] = app_id
            else:
                out["transport"] = sess.transport           # what this desktop RUNS: the transport applies when it starts, a running one keeps its own
                if transport != sess.transport:
                    out["transport_wanted"] = transport
            return out

    def _wait_ready(self, uid, app=None):
        path = sock_path(self.cfg, uid, app)
        end = time.time() + self.cfg.start_timeout
        while time.time() < end:
            try:
                if stat.S_ISSOCK(os.lstat(path).st_mode):
                    s = socket.socket(socket.AF_UNIX)
                    s.settimeout(2)
                    try:
                        s.connect(path)
                        verify_upstream_peer(s, uid)    # same rule as attach: the listener must be the user's
                        return True
                    finally:
                        s.close()
            except (OSError, ValueError):
                pass
            time.sleep(0.4)
        return False

    def stop(self, uid, session=None, public=None, admin=False, as_companion=False):
        """End a session: by the secret handle (its owner) or by public handle (owner or admin).
        A failed stop is audited but does not count toward the lockout. `as_companion`: the caller IS a companion
        account (the Log off button inside its desktop): it may stop ONLY the companion-mode desktop it runs."""
        with self._lock:
            if self._locked(uid):
                return dict(DENIED)
            sess = None
            if isinstance(session, str):
                rec = self.handles.get(self.H(session))
                if rec and rec["uid"] == uid:
                    sess = self.sessions.get(rec["gen"])
            elif session is None and isinstance(public, str):
                for s in self.sessions.values():
                    if not _ct_eq(s.public, public):
                        continue
                    if as_companion:
                        if s.mode == "companion" and s.run_uid == uid:
                            sess = s
                    elif admin or s.uid == uid:
                        sess = s
            if sess is None:
                return self._fail(uid, "stop", count=False)
            who = sess.run_uid
        with self._start_locks[who]:
            with self._lock:
                if self.sessions.get(sess.gen) is sess:
                    self._end_locked(sess, "logoff" if as_companion else "stopped")
            self._stop_unit(who, sess.app)
        self.audit("stop", uid, "ok", pub=sess.public)
        return {"ok": True}

    def revoke(self, uid, bridge, key):
        """Best-effort pagehide: drop one key (and nothing else). Same bindings as renew."""
        with self._lock:
            if self._locked(uid):
                return dict(DENIED)
            rec, sess = self._lookup_locked(key, uid, bridge, check_exp=False)
            if rec is None:
                return self._fail(uid, "revoke", count=False)
            self.keys.pop(self.H(key), None)
        self.audit("revoke", uid, "ok", pub=sess.public, bridge=bridge[0])
        return {"ok": True}

    # -- per-session timers ---------------------------------------------------
    def limits_for(self, uid, mode):
        """What this user may ask for in this mode: {max_disconnected, max_input_idle, max_lifetime, allow_keep}
        (0 = no cap). Today the same env caps for everybody; a later per-user/group policy replaces THIS function only."""
        c = self.cfg
        return {"max_disconnected": c.max_disconnected, "max_input_idle": c.max_input_idle,
                "max_lifetime": c.max_lifetime, "allow_keep": bool(c.allow_keep_running)}

    @staticmethod
    def _cap(v, cap):
        """v seconds under a cap (0 = none); a 0 (off) value under a cap becomes the cap."""
        if cap and cap > 0:
            return min(v, cap) if v else cap
        return v

    def _effective(self, s):
        """(disconnected, input_idle, lifetime, keep) in effect for a session: its overrides over the mode's defaults,
        under the caps. input_idle / lifetime 0 = off."""
        lim = self.limits_for(s.uid, s.mode)
        disc = self._cap(s.o_disc or self.cfg.ttl_for(s.mode), lim["max_disconnected"])
        inp = self._cap(s.o_input or self.cfg.input_ttl_for(s.mode), lim["max_input_idle"])
        life = self._cap(s.o_life or self.cfg.life_for(s.mode), lim["max_lifetime"])
        return disc, inp, life, bool(s.keep and lim["allow_keep"])

    def _attached_locked(self, s):
        return any(x.gen == s.gen and not x.closed for x in self.streams)

    def _due(self, s, now, attached):
        """Why the reaper ends this session now ("lifetime", "input-idle", "idle"), or None."""
        disc, inp, life, keep = self._effective(s)
        if life and now - s.started >= life:
            return "lifetime"                       # the hard limit: Keep Running and a connected browser do not stop it
        if keep:
            return None
        if attached:
            # the host cannot see input over WebRTC (it travels as encrypted UDP, the broker only relays the signalling): the no-input timer does NOT apply
            # to a WebRTC desktop, and nothing may end one that is in use (the disconnected timer and the maximum lifetime still apply)
            return "input-idle" if inp and s.transport != "webrtc" and now - s.last_input >= inp else None
        return "idle" if now - s.last_active >= disc else None

    def _idle_locked(self, s, now):
        """The timer report of a session (a stream attached = the disconnected timer is not counting down).
        *_left are whole seconds, never negative, None when that timer does not count now."""
        disc, inp, life, keep = self._effective(s)
        attached = self._attached_locked(s)
        left = lambda ttl, since: max(0, int(math.ceil(ttl - (now - since))))
        idle_left = None if keep or attached else left(disc, s.last_active)
        input_left = None if keep or not attached or not inp or s.transport == "webrtc" else left(inp, s.last_input)
        life_left = left(life, s.started) if life else None
        w = lambda ttl, v: v is not None and v <= self.cfg.warn_for(s.mode, ttl)
        return {"idle_ttl": int(disc), "idle_left": idle_left, "warn": w(disc, idle_left),
                "keep": keep, "input_ttl": int(inp), "input_applies": s.transport != "webrtc", "input_left": input_left, "input_warn": w(inp, input_left),
                "life_ttl": int(life), "life_left": life_left, "life_warn": w(life, life_left),
                "overrides": {"disconnected": s.o_disc, "input": s.o_input, "lifetime": s.o_life, "keep": bool(s.keep)}}

    def _idle_defaults(self, uid, mode):
        """The same report for a mode with no desktop running: what a new one would get."""
        tmp = Session(uid, "", None, 0, "", mode)
        disc, inp, life, _ = self._effective(tmp)
        return {"idle_ttl": int(disc), "idle_left": None, "warn": False, "keep": False,
                "input_ttl": int(inp), "input_left": None, "input_warn": False,
                "life_ttl": int(life), "life_left": None, "life_warn": False,
                "overrides": {"disconnected": 0, "input": 0, "lifetime": 0, "keep": False},
                "allow_keep": self.limits_for(uid, mode)["allow_keep"]}

    def _apply_timers_locked(self, s, t):
        """Store the validated request `t` on the session, clamped to the caps. Returns the names that were clamped."""
        lim = self.limits_for(s.uid, s.mode)
        clamped = []
        for key, attr, cap in (("disconnected", "o_disc", lim["max_disconnected"]), ("input", "o_input", lim["max_input_idle"]),
                               ("lifetime", "o_life", lim["max_lifetime"])):
            if key in t:
                v = t[key]
                if cap and v > cap:
                    v = int(cap); clamped.append(key)
                setattr(s, attr, v)
        if "keep" in t:
            if t["keep"] and not lim["allow_keep"]:
                clamped.append("keep")
            s.keep = bool(t["keep"]) and lim["allow_keep"]
        return clamped

    def set_timers(self, uid, timers, session=None, public=None, admin=False):
        """Change the timers of a RUNNING session: by its secret handle (the owner) or its public handle (the owner or
        an administrator). A companion account calling is refused before it gets here (_dispatch)."""
        t = validate_timers(timers)
        if t is None:
            return {"ok": False, "error": "invalid", "reason": "bad-timers"}
        with self._lock:
            if self._locked(uid):
                return dict(DENIED)
            sess = None
            if isinstance(session, str):
                rec = self.handles.get(self.H(session))
                if rec and rec["uid"] == uid:
                    sess = self.sessions.get(rec["gen"])
            elif session is None and isinstance(public, str):
                for x in self.sessions.values():
                    if _ct_eq(x.public, public) and (admin or x.uid == uid):
                        sess = x
            if sess is None:
                return self._fail(uid, "set-timers", count=False)
            clamped = self._apply_timers_locked(sess, t)
            sess.last_active = sess.last_input = self.now()      # an edit is activity: it never makes a warning worse
            self._persist_locked()
            view = self._idle_locked(sess, self.now())
        self.audit("set-timers", uid, "ok", pub=sess.public, clamped=",".join(clamped) or "-")
        return {"ok": True, "timers": view, "clamped": clamped}

    def note_input(self, st):
        """A client->server frame of stream `st` that is REAL input (see is_input): the input-idle clock restarts."""
        sess = self.sessions.get(st.gen)
        if sess is not None:
            sess.last_input = self.now()

    # -- persistence of the timer settings (not keys, not handles) across a broker restart ----------------
    def _persist_locked(self):
        path = self.cfg.sessions_file
        if not path:
            return
        recs = [dict({"gen": x.gen, "uid": x.uid, "mode": x.mode, "run_uid": x.run_uid, "invocation": x.invocation,
                      "started": x.started, "public": x.public, "disconnected": x.o_disc, "input": x.o_input, "lifetime": x.o_life, "keep": bool(x.keep),
                      "shims": list(x.shims)},
                     **({"app": x.app, "app_name": x.app_name, "app_icon": x.app_icon} if x.app else {}))
                for x in self.sessions.values()]
        tmp = path + ".tmp"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w") as fh:
                json.dump({"v": 1, "sessions": recs}, fh)
            os.replace(tmp, path)
        except OSError as exc:
            log.warning("could not save the session timers: %s", type(exc).__name__)

    def restore(self):
        """At broker start: re-adopt the desktops whose unit is still running (the broker restarting does not stop
        them) with their timer settings. Handles and keys are NOT restored: the page reconnects with Connect, which
        starts a fresh handle on the same desktop. The disconnected/input clocks restart now."""
        path = self.cfg.sessions_file
        if not path:
            return 0
        try:
            st = os.lstat(path)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_size > 1 << 20:
                return 0
            with open(path) as fh:
                doc = json.load(fh)
            recs = doc["sessions"]
            if not isinstance(recs, list):
                return 0
        except (OSError, ValueError, KeyError, TypeError):
            return 0
        n = 0
        for r in recs:
            try:
                uid, run_uid, mode, gen, inv = r["uid"], r["run_uid"], r["mode"], r["gen"], r["invocation"]
                t = validate_timers({k: r[k] for k in ("disconnected", "input", "lifetime", "keep")})
                started = float(r["started"])
                app = r.get("app")
                if not (isinstance(uid, int) and isinstance(run_uid, int) and mode in MODES and isinstance(gen, str)
                        and re.match(r"^[A-Za-z0-9_-]{16}\Z", gen) and isinstance(inv, str) and t is not None
                        and self.cfg.uid_ok(uid)):
                    continue
                app_name = app_icon = ""
                if app is not None:                             # an application session: its id, name and icon must still satisfy the schema
                    sch = self.schemas()
                    app_name, app_icon = r.get("app_name", ""), r.get("app_icon", "")
                    if not (isinstance(app, str) and AP.APP_ID_RE.match(app)
                            and not AP.check(sch.profile["properties"]["name"], app_name, sch)
                            and not AP.check(sch.profile["properties"]["icon"], app_icon, sch)):
                        continue
                if mode == "companion":
                    comp = self.companions.active_for(uid)
                    if comp is None or comp[0] != run_uid:
                        continue
                elif run_uid != uid:
                    continue
                with self._start_locks[run_uid]:
                    active, cur = self._state(run_uid, app)
                    if not active or cur != inv:
                        continue                                # the desktop is gone or was replaced: nothing to keep
                    with self._lock:
                        if ((uid, mode) in self.by_uid if app is None else (uid, mode, app) in self.by_app) or gen in self.sessions:
                            continue
                        pub = r.get("public")        # the SAME public id across a broker restart or deploy (it is not a secret)
                        if not (isinstance(pub, str) and PUBLIC_RE.match(pub)) or any(x.public == pub for x in self.sessions.values()):
                            pub = self._public(gen)
                        sess = Session(uid, gen, inv, self.now(), pub, mode, run_uid, app=app, app_name=app_name, app_icon=app_icon)
                        sess.started = min(started, self.now())
                        self._adopt_transport(sess)
                        self.sessions[gen] = sess
                        if app is None:
                            self.by_uid[(uid, mode)] = gen
                        else:
                            self.by_app[(uid, mode, app)] = gen
                        sess.o_disc, sess.o_input, sess.o_life, sess.keep = t["disconnected"], t["input"], t["lifetime"], t["keep"]
                        sh = r.get("shims")
                        if isinstance(sh, list) and len(sh) <= 16 and all(isinstance(i, str) and SH.SHIM_ID_RE.match(i) for i in sh):
                            sess.shims = list(sh)
                        n += 1
            except (KeyError, TypeError, ValueError):
                continue
        with self._lock:
            self._persist_locked()
        if n:
            log.info("restored %d running desktop(s) with their timer settings", n)
        if self.cfg.webrtc is not None:
            threading.Thread(target=self._wr_reconcile, daemon=True).start()     # registrations of desktops this broker no longer has are released
        return n

    def list(self, uid, admin, companion=False):
        with self._lock:
            now = self.now()
            rows = []
            for s in self.sessions.values():
                if admin or s.uid == uid or (companion and s.run_uid == uid and s.mode == "companion"):
                    rep_ = self._idle_locked(s, now)
                    rows.append({"public": s.public, "uid": s.uid, "run_uid": s.run_uid, "mode": s.mode,
                                 "since": int(s.started),
                                 "streams": sum(1 for x in self.streams if x.gen == s.gen and x.active and not x.closed),
                                 "idle": int(now - s.last_active), "shims": list(s.shims), "transport": s.transport})
                    if s.app:
                        rows[-1].update({"app": s.app, "app_name": s.app_name, "app_icon": s.app_icon})
                    rows[-1].update(rep_)
        return {"ok": True, "sessions": rows}

    def is_app_stream(self, st):
        with self._lock:
            s = self.sessions.get(st.gen)
            return bool(s and s.app)

    def check_app_gone(self, st):
        """The upstream of an application stream dropped: look at the unit now instead of waiting for the next sweep, and end the
        session (which tells the page why) if the application is gone."""
        with self._lock:
            s = self.sessions.get(st.gen)
        if s is not None:
            try:
                self._reap_if_gone(s)
            except Exception:                                   # noqa: BLE001 -- the sweeper will do it
                log.exception("app-gone check failed")

    # -- the application bar's operations (docs/APPS.md): act on the caller's OWN application session, by its public id (sid) --------
    # Owner only, uid-checked like `resume`: an administrator, another user and a companion account (refused earlier, in _dispatch)
    # get the same answer as for a session that does not exist. They reach the launcher (edy-rdp-selkies-app-exec) through its control
    # channel (edy_rdp_appctl): a UNIX socket in the RUN-AS user's runtime directory that only this root process may use.
    def _own_app_session(self, uid, public, op):
        if not self.cfg.uid_ok(uid):
            return None, self._fail(uid, op, why="uid-policy")
        if not isinstance(public, str) or not PUBLIC_RE.match(public):
            return None, self._fail(uid, op, count=False, why="bad-request")
        with self._lock:
            if self._locked(uid):
                return None, dict(DENIED)
            s = self._session_by_public_locked(uid, public)
            if s is None or not s.app:
                self.audit(op, uid, "unavailable", pub=public[:16])
                return None, {"ok": False, "error": "unavailable", "reason": "not-running"}
            return (s.run_uid, s.app, s.public, s.gen), None

    def _ctl(self, uid, op, public, req, timeout=15.0):
        """One command to the launcher of the caller's own application session; the answer, or {"ok": false, ...}."""
        info, err = self._own_app_session(uid, public, op)
        if err is not None:
            return err
        run_uid, app, pub, _gen = info
        try:
            r = CT.request(CT.ctl_path(os.path.join(self.cfg.sock_dir, str(run_uid)), app), run_uid, req, timeout=timeout)
        except CT.CtlError as e:
            self.audit(op, uid, "failed", pub=pub, why=e.code)
            return {"ok": False, "error": "unavailable", "reason": e.code, "message": e.msg}
        self.audit(op, uid, "ok" if r.get("ok") else "refused", pub=pub, **({"why": str(r.get("error"))[:24]} if not r.get("ok") else {}))
        if not r.get("ok"):                                             # the launcher's refusal, in the broker's usual shape
            r = {"ok": False, "error": "refused", "reason": str(r.get("error") or "failed")[:32], "message": str(r.get("message") or "")[:200]}
        return r

    def _windows_clean(self, uid, pub, wins):
        """The launcher's window list, validated (it comes from the user's own process), and one audit line per window opened or closed
        since the last list of this session: key, class and title only, never window contents."""
        out = []
        for w in (wins if isinstance(wins, list) else [])[:WIN_MAX]:
            if not isinstance(w, dict) or not isinstance(w.get("key"), str) or not WIN_KEY_RE.match(w["key"]):
                continue
            def txt(v, n):
                return v[:n] if isinstance(v, str) else ""
            par = w.get("parent")
            out.append({"key": w["key"], "title": txt(w.get("title"), 200), "class": txt(w.get("class"), 80),
                        "pid": w.get("pid") if isinstance(w.get("pid"), int) and not isinstance(w.get("pid"), bool) else None,
                        "type": w.get("type") if w.get("type") in ("normal", "dialog", "menu", "tooltip", "other") else "other",
                        "parent": par if isinstance(par, str) and WIN_KEY_RE.match(par) else None,
                        "state": w.get("state") if w.get("state") in ("normal", "fullscreen") else "normal"})
        prev = self._win_seen.get(pub)
        now = {w["key"]: w for w in out}
        if prev is not None:
            for k, w in now.items():
                if k not in prev:
                    self.audit("window-open", uid, "ok", pub=pub, key=k, cls=json.dumps(w["class"]), title=json.dumps(w["title"]))
            for k, w in prev.items():
                if k not in now:
                    self.audit("window-close", uid, "ok", pub=pub, key=k, cls=json.dumps(w["class"]), title=json.dumps(w["title"]))
        self._win_seen[pub] = now
        if len(self._win_seen) > 256:                       # sessions come and go: keep the table small
            for k in list(self._win_seen)[:64]:
                self._win_seen.pop(k, None)
        return out

    def app_control(self, uid, op, req):
        """close | kill | restart | log | ls | put | get on the caller's own application session (`op` is the broker op name)."""
        pub = req.get("public")
        if op == "app-close":
            g = req.get("grace")
            return self._ctl(uid, op, pub, {"cmd": "close", **({"grace": g} if isinstance(g, int) and not isinstance(g, bool) and 1 <= g <= 120 else {})})
        if op == "app-kill":
            return self._ctl(uid, op, pub, {"cmd": "kill"})
        if op == "app-restart":
            return self._ctl(uid, op, pub, {"cmd": "restart"})
        if op == "app-log":
            n = req.get("lines")
            n = n if isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= CT.LOG_LINES else 200
            r = self._ctl(uid, op, pub, {"cmd": "log", "lines": n})
            if r.get("ok"):
                r["lines"] = [str(x) for x in (r.get("lines") or [])][-n:]
            return r
        if op == "app-windows":
            r = self._ctl(uid, op, pub, {"cmd": "windows"})
            if r.get("ok"):
                r["windows"] = self._windows_clean(uid, pub, r.get("windows"))
            return r
        if op in ("app-win-focus", "app-win-close"):
            key = req.get("key")
            if not isinstance(key, str) or not WIN_KEY_RE.match(key):
                self.audit(op, uid, "refused", pub=str(pub)[:16], why="bad-key")
                return {"ok": False, "error": "invalid", "reason": "bad-key", "message": "bad window key"}
            r = self._ctl(uid, op, pub, {"cmd": op[4:], "key": key})
            if not r.get("ok") and r.get("reason") == "gone":
                r["message"] = "This window was closed."
            return r
        d, name = req.get("dir", ""), req.get("name")
        try:
            CT.split_rel(d)                                              # refused here too: `..`, absolute, NUL never reach the launcher
            if op != "app-ls":
                CT._check_component(name)
        except CT.CtlError as e:
            self.audit(op, uid, "refused", pub=str(pub)[:16], why=e.code)
            return {"ok": False, "error": "invalid", "reason": e.code, "message": e.msg}
        if op == "app-ls":
            return self._ctl(uid, op, pub, {"cmd": "ls", "dir": d})
        if op == "app-get":
            off, ln = req.get("offset", 0), req.get("length", CT.CHUNK_DOWN)
            if not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in (off, ln)) or ln < 1:
                return {"ok": False, "error": "invalid", "reason": "bad-request"}
            return self._ctl(uid, op, pub, {"cmd": "get", "dir": d, "name": name, "offset": off, "length": min(ln, CT.CHUNK_DOWN)}, timeout=30.0)
        if op == "app-put":
            off, uid_ = req.get("offset"), req.get("id")
            data = req.get("data", "")
            if req.get("abort"):
                return self._ctl(uid, op, pub, {"cmd": "put", "dir": d, "name": name, "id": uid_, "offset": 0, "abort": True})
            if not isinstance(off, int) or isinstance(off, bool) or off < 0 or not isinstance(data, str) or len(data) > 2 * CT.CHUNK_UP \
                    or not isinstance(uid_, str) or not CT.UPLOAD_ID_RE.match(uid_):
                return {"ok": False, "error": "invalid", "reason": "bad-request"}
            try:
                raw = len(CT.unb64(data, CT.CHUNK_UP * 2))
            except CT.CtlError as e:
                return {"ok": False, "error": "invalid", "reason": e.code}
            if off + raw > self.cfg.max_upload:
                self.audit(op, uid, "refused", pub=str(pub)[:16], why="too-large")
                self._ctl(uid, op, pub, {"cmd": "put", "dir": d, "name": name, "id": uid_, "offset": 0, "abort": True})   # drop the partial file
                return {"ok": False, "error": "invalid", "reason": "too-large",
                        "message": "The file is larger than the upload limit (%d MiB)." % (self.cfg.max_upload // (1024 * 1024))}
            return self._ctl(uid, op, pub, {"cmd": "put", "dir": d, "name": name, "id": uid_, "offset": off, "data": data,
                                            "final": bool(req.get("final")), "overwrite": bool(req.get("overwrite")), "max": self.cfg.max_upload},
                             timeout=30.0)
        return dict(DENIED)

    def _drop_handle_locked(self, hh):
        self.handles.pop(hh, None)
        for kh in [k for k, v in self.keys.items() if v["hsh"] == hh]:
            self.keys.pop(kh, None)

    def _end_locked(self, sess, why, keep=False):
        """Revoke every handle, key and stream (reserved or live) of one session."""
        self.sessions.pop(sess.gen, None)
        if sess.wr_port is not None:
            self._wr_release_async(sess.wr_port, settle=True)   # the forwarder stops listening and forgets the ICE credentials; the port is reusable after that
        if self.by_uid.get((sess.uid, sess.mode)) == sess.gen:
            self.by_uid.pop((sess.uid, sess.mode), None)
        if sess.app and self.by_app.get((sess.uid, sess.mode, sess.app)) == sess.gen:
            self.by_app.pop((sess.uid, sess.mode, sess.app), None)
        for hh in [h for h, v in self.handles.items() if v["gen"] == sess.gen]:
            self._drop_handle_locked(hh)
        for kh in [k for k, v in self.keys.items() if v["gen"] == sess.gen]:
            self.keys.pop(kh, None)
        notice = target_closed_event(sess, why, keep)
        for st in [s for s in self.streams if s.gen == sess.gen]:
            if notice is not None and st.target_notifier is not None and not st.closed:
                st.notify_target_closed(notice)     # tells the page, then closes the stream
            else:
                st.close()
        self.streams = [s for s in self.streams if not s.closed and not s.target_event.is_set()]
        self._persist_locked()
        self.audit("session-end", sess.uid, "ok", pub=sess.public, why=why)

    # -- companion account (owner-keyed by SO_PEERCRED; a user can only act on their OWN companion) -----------
    # ADMIN GATE: none beyond the broker's uid policy (cockpit-guac-rdp member, real login account). The
    # "Proving administrator mode" proof lives in the relay's in-memory token table, which the broker cannot
    # verify; no new scheme was invented. See docs/SELKIES.md, "Separate account".
    def companion_status(self, uid):
        if not self.cfg.uid_ok(uid):
            return self._fail(uid, "companion-status", count=False, why="uid-policy")
        return self.companions.status(uid)

    def _companion_unit(self, action, uid):
        """Run the ONE-SHOT provisioning unit for exactly `uid` (the caller's own) and return its sanitized result.
        The broker itself never creates or locks an account: its sandbox is unchanged. The unit writes the result
        words to a root-only file; a missing/invalid file is `helper-failed`."""
        rf = C.result_path(self.cfg, uid)
        try:
            os.unlink(rf)
        except OSError:
            pass
        unit = "edy-rdp-selkies-companion-%s@%d.service" % (action, uid)
        try:
            self.companions._run(["systemctl", "start", "--wait", unit], timeout=self.cfg.companion_timeout)
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("%s failed: %s", unit, e)
        r = C.read_result(rf, self.cfg.secret_uid)
        try:
            os.unlink(rf)
        except OSError:
            pass
        return C.sanitize_result(r)

    def companion_enable(self, uid):
        if not self.cfg.uid_ok(uid):
            return self._fail(uid, "companion-enable", why="uid-policy")
        with self._lock:
            if self._locked(uid):
                return dict(DENIED)
            last = self._last_companion.get(uid)
            if last is not None and self.now() - last < self.cfg.companion_interval:
                return {"ok": False, "error": "unavailable", "reason": "throttled"}
            self._last_companion[uid] = self.now()
        r = self._companion_unit("enable", uid)
        if r.get("ok"):
            self.audit("companion-enable", uid, "ok", name=r.get("name"), created=r.get("created"))
        else:
            self.audit("companion-enable", uid, "refused", reason=r.get("error"))
        return r

    def companion_disable(self, uid):
        """Stop the caller's companion desktop (the broker's existing rights), then lock the password and unmap
        through the one-shot unit. The account and its home are KEPT."""
        if not self.cfg.uid_ok(uid):
            return self._fail(uid, "companion-disable", why="uid-policy")
        with self._lock:
            if self._locked(uid):
                return dict(DENIED)
        comp = self.companions.active_for(uid)
        if comp is not None:
            cuid = comp[0]
            with self._start_locks[cuid]:
                with self._lock:
                    ended = [x for x in self.sessions.values() if x.uid == uid and x.mode == "companion"]
                    for x in ended:                      # the companion desktop and every application session it runs
                        self._end_locked(x, "disabled")
                for x in ended:
                    if x.app:
                        self.sysd.stop(cuid, app=x.app)
                self.sysd.stop(cuid)
        r = self._companion_unit("disable", uid)
        self.audit("companion-disable", uid, "ok" if r.get("ok") else "refused", reason=r.get("error"))
        return r

    # -- keys ----------------------------------------------------------------
    def _mint_locked(self, uid, hsh, gen, bridge):
        key = secrets.token_urlsafe(32)
        exp = self.now() + self.cfg.key_ttl
        self.keys[self.H(key)] = {"uid": uid, "hsh": hsh, "gen": gen, "bridge": tuple(bridge), "exp": exp}
        mine = [k for k, v in self.keys.items() if v["hsh"] == hsh]
        for k in mine[:-self.cfg.max_keys_per_handle]:
            self.keys.pop(k, None)
        return key, exp

    def issue(self, uid, bridge, session, mode=None):
        with self._lock:
            if self._locked(uid):
                return dict(DENIED)
            hh = self.H(session if isinstance(session, str) else "")
            rec = self.handles.get(hh)
            sess = self.sessions.get(rec["gen"]) if rec else None
            ok = bool(rec and sess) and _ct_eq(rec["uid"], uid) and _ct_eq(sess.uid, uid)
            if ok and mode is not None and sess.mode != mode:
                ok = False
            if not ok:
                return self._fail(uid, "issue")
            if not self._issue_rate_ok(uid):
                return self._fail(uid, "issue", count=False, why="rate-limited")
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
            if not self._issue_rate_ok(uid):
                return self._fail(uid, "renew", count=False, why="rate-limited")
            self.keys.pop(self.H(key), None)                    # the old key is revoked
            nkey, exp = self._mint_locked(uid, rec["hsh"], rec["gen"], bridge)
            sess.last_active = self.now()
        self.audit("renew", uid, "ok", pub=sess.public, bridge=bridge[0])
        return {"ok": True, "key": nkey, "exp": exp, "ttl": int(self.cfg.key_ttl)}

    def check_attach(self, uid, bridge, key, path, protocols, client=None, mode=None, host=None):
        """The ONLY place a key's expiry is checked. On success the stream slot is RESERVED here,
        under the same lock: returns (session, stream, None); else (None, None, denied).

        `client` is the attaching page's random id (not a secret, never logged). The NEWEST attach takes
        over: every other live stream of this uid+session that belongs to a DIFFERENT page (both ids
        present and different) is marked superseded (audit `supersede`) and listed in `stream.supersedes`
        for the transport to notify and close. A page's own reconnects, renewals and re-issues carry the
        same id and never supersede anything."""
        with self._lock:
            if self._locked(uid):
                return None, None, dict(DENIED)
            rec, sess = self._lookup_locked(key, uid, bridge)
            if rec is None or not isinstance(path, str) or not (_SIGNAL_RE if sess.transport == "webrtc" else _PATH_RE).match(path) \
               or not isinstance(protocols or "", str) or not _PROTO_RE.match(protocols or "") \
               or (mode is not None and sess.mode != mode):
                return None, None, self._fail(uid, "attach")
            if sum(1 for s in self.streams if s.uid == uid and not s.closed) >= self.cfg.max_streams_per_uid:
                return None, None, self._fail(uid, "attach", why="stream-limit")
            if not isinstance(client, str) or not _CLIENT_RE.match(client):
                client = None
            st = Stream(uid, sess.gen, tuple(bridge), client=client)
            st.host = self._host_hint(host)
            if client is not None:
                for old in self.streams:
                    if old.uid == uid and old.gen == sess.gen and not old.closed and not old.superseded \
                       and old.client is not None and old.client != client:
                        old.superseded = True
                        st.supersedes.append(old)
                        self.audit("supersede", uid, "ok", pub=sess.public, bridge=old.bridge[0], by=bridge[0])
            self.streams.append(st)                             # reserved: counts against the cap, closed with the session
            sess.last_active = self.now()
            return sess, st, None

    def activate_stream(self, st):
        """After the upstream is connected: re-validate that the session this slot was reserved for is
        still the live one. False means the caller must tear the upstream down."""
        with self._lock:
            sess = self.sessions.get(st.gen)
            if st.closed or sess is None or sess.uid != st.uid or st not in self.streams:
                self._release_locked(st)
                return False
            st.active = True
            sess.last_input = self.now()                        # a (re)attach starts the input-idle clock
        self.audit("attach", st.uid, "ok", pub=sess.public, bridge=st.bridge[0])
        return True

    def _release_locked(self, st):
        st.close()
        self.streams = [s for s in self.streams if s is not st and not s.closed]

    def release_stream(self, st):
        with self._lock:
            self._release_locked(st)

    def stream_ended(self, st):
        st.close()
        with self._lock:
            self.streams = [s for s in self.streams if s is not st and not s.closed]
            sess = self.sessions.get(st.gen)
            if sess:
                sess.last_active = self.now()
        if st.active:
            self.audit("detach", st.uid, "ok", bridge=st.bridge[0])

    # -- background upkeep ---------------------------------------------------
    def _lifecycle_end(self, s):
        """(reason, keep) the launcher left for an application that its lifecycle shim ended ('<reason>[ keep]' in the run-as user's runtime
        directory), else (None, False). The file belongs to the user, so it is read as untrusted: a regular file of that uid, no symlink, at
        most 64 bytes, and only a fixed reason is ever used. It is removed after reading."""
        path = CT.end_path(os.path.join(self.cfg.sock_dir, str(s.run_uid)), s.app)
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return None, False
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != s.run_uid or st.st_size > 64:
                return None, False
            text = os.read(fd, 64).decode("ascii", "replace").strip()
        except OSError:
            return None, False
        finally:
            os.close(fd)
            try:
                os.unlink(path)
            except OSError:
                pass
        parts = text.split()
        if parts and parts[0] in LIFECYCLE_WHY and parts[1:] in ([], ["keep"]):
            return parts[0], parts[1:] == ["keep"]
        return None, False

    @staticmethod
    def unit_of_pid(pid):
        """(user uid, unit name) a process belongs to, read from /proc/<pid>/cgroup (cgroup v2 `0::/user.slice/user-N.slice/user@N.service/
        app.slice/<unit>`), or (None, None). Only the user manager's own units count: a path not under user@N.service is refused."""
        try:
            with open("/proc/%d/cgroup" % pid) as fh:
                lines = fh.read().splitlines()
        except (OSError, ValueError):
            return None, None
        for ln in lines:
            if not ln.startswith("0::"):
                continue
            parts = [x for x in ln[3:].split("/") if x]
            for i, x in enumerate(parts):
                m = re.match(r"^user@([0-9]+)\.service\Z", x)
                if m and i + 1 < len(parts):
                    unit = next((y for y in parts[i + 1:] if y.endswith(".service")), None)
                    return int(m.group(1)), unit
        return None, None

    def app_ended(self, uid, pid, req):
        """The launcher of application instance `app` says the program ended (or its lifecycle ended it): end the session NOW, so the pop-out
        closes at once, and let the unit teardown (seconds) go on in the background. The caller is the peer of the socket: its uid must be the
        session's run uid AND its pid must sit in that session's own unit (edy-rdp-selkies-app@<app>.service of that user's manager) -- nothing
        in the body names who is asking. `reason` is one of APP_END_REASONS. Rate limited; every call is audited. The 2 s sweep remains the
        fallback: a session already ended here is no longer in the table, so its later unit-gone pass is a no-op (no second event)."""
        app, reason, keep = req.get("app"), req.get("reason"), req.get("keep", False)
        with self._lock:
            now = self.now()
            dq = self._ended_hits[uid]
            while dq and dq[0] < now - APP_ENDED_WINDOW:
                dq.popleft()
            if len(dq) >= APP_ENDED_MAX:
                self.audit("app-ended", uid, "denied", why="rate-limited")
                return dict(DENIED)
            dq.append(now)
        if not (isinstance(app, str) and AP.APP_ID_RE.match(app)) or reason not in APP_END_REASONS or not isinstance(keep, bool):
            self.audit("app-ended", uid, "denied", why="bad-request")
            return dict(DENIED)
        unit_uid, unit = self.unit_of_pid(pid)
        if unit_uid != uid or unit != APP_UNIT % app:
            self.audit("app-ended", uid, "denied", why="not-the-unit", pid=pid)
            return dict(DENIED)
        with self._lock:
            sess = next((s for s in self.sessions.values() if s.app == app and s.run_uid == uid), None)
            if sess is None:
                self.audit("app-ended", uid, "noop", why="no-session", pid=pid)
                return {"ok": True, "ended": False}
            self._lifecycle_end(sess)                               # consume the end-reason file the launcher also left (the body is what counts)
            self._end_locked(sess, "unit-gone" if reason == "exited" else reason, keep)
        self.audit("app-ended", uid, "ok", pub=sess.public, why=reason, pid=pid)
        threading.Thread(target=self._finish_ended, args=(sess,), daemon=True).start()
        return {"ok": True, "ended": True}

    def _finish_ended(self, s):
        """The slow half of an application ending (the same as _reap_if_gone's): stop the unit, remove the instance's files and the linger."""
        try:
            with self._start_locks[s.run_uid]:
                if (s.uid, s.mode, s.app) not in self.by_app:
                    self._stop_unit(s.run_uid, s.app)
        except Exception:                                           # noqa: BLE001
            log.exception("app-ended cleanup failed")

    def _reap_if_gone(self, s):
        """If the unit of session `s` is gone (or is another invocation), end the session and, for an application that exited, remove
        its files. True when it was gone."""
        active, inv = self._state(s.run_uid, s.app)
        with self._lock:
            if s.gen not in self.sessions:
                return True
            if not active or inv != s.invocation:
                why, keep = self._lifecycle_end(s) if s.app else (None, False)
                self._end_locked(s, why or "unit-gone", keep)
                gone = True
            else:
                gone = False
        if gone:
            if s.app and active is False:
                # the application exited (its launcher stopped the unit): remove this instance's password/profile files and,
                # if nothing else of the user runs, the linger we enabled. A desktop that went away is left as it always was.
                with self._start_locks[s.run_uid]:
                    if (s.uid, s.mode, s.app) not in self.by_app:
                        self._stop_unit(s.run_uid, s.app)
        return gone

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
        try:
            self._wr_maintain()
        except Exception:                                       # noqa: BLE001 -- never let the transport's upkeep stop the reaper
            log.exception("webrtc upkeep failed")
        for s in sessions:
            if self._reap_if_gone(s):
                continue
            with self._lock:
                if s.gen not in self.sessions:
                    continue
                attached = self._attached_locked(s)
                if attached:
                    s.last_active = self.now()
                why = self._due(s, self.now(), attached)
                if why is None:
                    continue
            # due: stop it UNDER the uid's start lock and re-check, so a start() that mints a new handle
            # between the check above and the stop below cannot have its unit killed from under it
            with self._start_locks[s.run_uid]:
                with self._lock:
                    cur = self.sessions.get(s.gen)
                    why = self._due(s, self.now(), self._attached_locked(s)) if cur is s else None
                    if why is None:
                        continue
                    self._end_locked(s, why)
                self._stop_unit(s.run_uid, s.app)


# --------------------------------------------------------------------------- transport

class FrameTimeout(Exception):
    pass


def _recv_exact(sock, n, deadline=None, first_timeout=None):
    """Exactly n bytes into ONE preallocated buffer. `first_timeout` applies to the first byte only
    (idle wait); once a byte has arrived, everything must complete before `deadline` (monotonic).
    Returns bytes, or None on EOF."""
    if n == 0:
        return b""
    buf = bytearray(n)
    view = memoryview(buf)
    got = 0
    while got < n:
        if got == 0 and first_timeout is not None:
            sock.settimeout(first_timeout)
        elif deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise FrameTimeout()
            sock.settimeout(left)
        else:
            sock.settimeout(None)
        try:
            k = sock.recv_into(view[got:], n - got)
        except socket.timeout:
            raise FrameTimeout()
        if k == 0:
            return None
        got += k
    return bytes(buf)


def _recvn(sock, n):
    return _recv_exact(sock, n)


def read_frame(sock, idle=None, frame_deadline=None, ctrl_only=False):
    """One frame: (type, payload) or None on EOF. The 4-byte header is read with the idle timeout
    for its first byte and the frame deadline for the rest; the declared length is capped (64 KiB
    for control frames, 8 MiB for data) BEFORE any buffer is allocated."""
    first = _recv_exact(sock, 1, first_timeout=idle) if idle is not None else _recv_exact(sock, 1)
    if first is None:
        return None
    dl = (time.monotonic() + frame_deadline) if frame_deadline else None
    rest = _recv_exact(sock, 3, deadline=dl)
    if rest is None:
        return None
    n, = struct.unpack(">I", first + rest)
    if n < 1 or n > MAX_DATA_FRAME + 1:
        return None
    t = _recv_exact(sock, 1, deadline=dl)
    if t is None:
        return None
    if (t[0] == 0 or ctrl_only) and n - 1 > MAX_CTRL_FRAME:
        return None
    body = _recv_exact(sock, n - 1, deadline=dl)
    return None if body is None else (t[0], body)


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


class WsReader:
    """Reads WebSocket messages from a SERVER. Fragment state survives interleaved control frames
    (RFC 6455 5.4: a ping may arrive in the middle of a fragmented message). A protocol violation
    raises ValueError so the caller closes the stream cleanly: masked server frames, reserved
    bits, oversize or fragmented control frames, a continuation with nothing to continue, a new
    data frame in the middle of a message."""

    def __init__(self, sock, limit=MAX_DATA_FRAME):
        self.sock, self.limit = sock, limit
        self.first = None
        self.msg = bytearray()

    def read(self):
        """(opcode, payload): a complete data message (1/2) or a control frame (8/9/10); None on EOF."""
        while True:
            h = _recv_exact(self.sock, 2)
            if h is None:
                return None
            fin, rsv, op, masked, n = h[0] & 0x80, h[0] & 0x70, h[0] & 0x0F, h[1] & 0x80, h[1] & 0x7F
            if rsv or masked:
                raise ValueError("protocol error: reserved bits or masked server frame")
            if n == 126:
                ext = _recv_exact(self.sock, 2)
                n, = struct.unpack(">H", ext) if ext else (0,)
            elif n == 127:
                ext = _recv_exact(self.sock, 8)
                n, = struct.unpack(">Q", ext) if ext else (0,)
            if op >= 8:
                if not fin or n > 125:
                    raise ValueError("protocol error: bad control frame")
            elif n + len(self.msg) > self.limit:
                raise ValueError("message too large")
            p = _recv_exact(self.sock, n) if n else b""
            if p is None:
                return None
            if op >= 8:
                return op, p                                    # does NOT touch the fragment state
            if op in (1, 2):
                if self.first is not None:
                    raise ValueError("protocol error: data frame inside a fragmented message")
                self.first, self.msg = op, bytearray(p)
            elif op == 0:
                if self.first is None:
                    raise ValueError("protocol error: continuation without a message")
                self.msg += p
            else:
                raise ValueError("protocol error: unknown opcode")
            if fin:
                out, first = bytes(self.msg), self.first
                self.first, self.msg = None, bytearray()
                return first, out


def ws_read(sock):
    """One message from a server (kept for tests/simple callers)."""
    return WsReader(sock).read()


class Server:
    DRAIN_WAIT = 6.0                         # seconds a dropped application stream waits to learn whether its session ended

    def __init__(self, broker, listener):
        self.b = broker
        self.listener = listener
        self._conn_lock = threading.Lock()
        self._conns = collections.Counter()
        self._total = 0

    def serve_forever(self):
        threading.Thread(target=self._sweeper, daemon=True).start()
        while True:
            try:
                conn, _ = self.listener.accept()
            except InterruptedError:
                continue
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _sweeper(self):
        while True:
            time.sleep(2)
            try:
                self.b.sweep()
            except Exception:                                   # noqa: BLE001
                log.exception("sweep failed")

    def _admit(self, uid):
        cfg = self.b.cfg
        with self._conn_lock:
            if self._total >= cfg.max_conns_total or self._conns[uid] >= cfg.max_conns_per_uid:
                return False
            self._conns[uid] += 1
            self._total += 1
            return True

    def _leave(self, uid):
        with self._conn_lock:
            self._conns[uid] -= 1
            if self._conns[uid] <= 0:
                del self._conns[uid]
            self._total -= 1

    def _handle(self, conn):
        admitted = None
        try:
            uid, bridge = peer_of(conn)
            if not self._admit(uid):
                self.b.audit("connect", uid, "denied", why="connection-cap")
                return
            admitted = uid
            cfg = self.b.cfg
            for _ in range(cfg.max_requests_per_conn):
                fr = read_frame(conn, idle=cfg.first_byte_timeout, frame_deadline=cfg.frame_deadline)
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
        except (OSError, struct.error, FrameTimeout):
            pass
        except Exception:                                       # noqa: BLE001
            log.exception("request failed")
        finally:
            if admitted is not None:
                self._leave(admitted)
            try:
                conn.close()
            except OSError:
                pass

    def _dispatch(self, op, uid, bridge, req):
        b = self.b
        mode = req.get("mode")
        if op == "app-ended":
            # pushed by the application's own launcher (runs as the session's run uid, so a companion account too); authenticated by
            # SO_PEERCRED and the unit cgroup of the peer, never by the body
            return b.app_ended(uid, bridge[0], req)
        if mode is not None and mode not in MODES:
            return dict(DENIED)
        if b.companions.owner_of(uid) is not None:
            # The caller IS a companion account (the Log off button in its own desktop): list and stop of the
            # companion desktop it runs, nothing else.
            if op == "list":
                return b.list(uid, False, companion=True)
            if op == "stop" and "session" not in req:
                return b.stop(uid, public=req.get("public"), as_companion=True)
            return dict(DENIED)
        if op == "probe":
            return b.probe(uid, bridge, req.get("host"))
        if op == "switch-transport":
            return b.switch_transport(uid, req.get("public"))
        if op == "shims":
            return b.shims_for(uid, mode or "login", profile=req.get("app"), catalog=req.get("catalog"))
        if op == "shims-report":
            return b.shims_report(uid)
        if op == "companion-status":
            return b.companion_status(uid)
        if op == "companion-enable":
            return b.companion_enable(uid)
        if op == "companion-disable":
            return b.companion_disable(uid)
        if op == "start":
            return b.start(uid, mode, req.get("timers"), profile=req.get("app"), catalog=req.get("catalog"), connection=req.get("connection"),
                           transport=req.get("transport"), host=req.get("host"), bridge=bridge)
        if op == "resume":
            if "public" in req:                                  # the pop-out's sid=: exactly that session
                return b.resume(uid, mode, req.get("app"), public=req.get("public"))
            return b.resume(uid, mode or "login", req.get("app"))
        if op == "set-timers":
            return b.set_timers(uid, req.get("timers"), session=req.get("session") if "session" in req else None,
                                public=req.get("public"), admin=in_group(uid, b.cfg.admin_group) or uid == 0)
        if op in APP_OPS:
            return b.app_control(uid, op, req)
        if op == "issue":
            return b.issue(uid, bridge, req.get("session"), mode)
        if op == "renew":
            return b.renew(uid, bridge, req.get("key"))
        if op == "revoke":
            return b.revoke(uid, bridge, req.get("key"))
        if op == "stop":
            return b.stop(uid, session=req.get("session")) if "session" in req \
                else b.stop(uid, public=req.get("public"), admin=in_group(uid, b.cfg.admin_group) or uid == 0)
        if op == "list":
            return b.list(uid, in_group(uid, b.cfg.admin_group) or uid == 0)
        return dict(DENIED)

    def _attach(self, conn, uid, bridge, req):
        b = self.b
        sess, st, denied = b.check_attach(uid, bridge, req.get("key"), req.get("path"), req.get("protocols"),
                                          req.get("client"), req.get("mode") if req.get("mode") in MODES else None, host=req.get("host"))
        if denied:
            ctrl(conn, denied)
            return
        st.notifier = lambda: self._write(st, conn, 0, json.dumps(SUPERSEDED).encode())
        st.target_notifier = lambda payload: self._write(st, conn, 0, payload)
        self._retire_superseded(st)
        up = None
        try:
            try:
                up = self._upstream(sess, req["path"], req.get("protocols") or "")
            except (OSError, ValueError) as exc:
                b.audit("attach", uid, "upstream-failed", why=type(exc).__name__)
                ctrl(conn, {"ok": False, "error": "unavailable", "reason": "upstream"})
                return
            conn_ref, up_ref = conn, up

            def closer():
                for s in (up_ref, conn_ref):
                    try:
                        s.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
            st.bind(closer)
            if not b.activate_stream(st):                       # the session ended while we were connecting
                ctrl(conn, dict(DENIED))
                return
            ctrl(conn, {"ok": True})
            t = threading.Thread(target=self._down, args=(up, conn, st), daemon=True)
            t.start()
            self._up(conn, up, st)
            t.join(timeout=2)
        except (OSError, FrameTimeout):
            pass
        finally:
            b.release_stream(st)
            b.stream_ended(st)
            if up is not None:
                try:
                    up.close()
                except OSError:
                    pass

    @staticmethod
    def _write(st, conn, typ, payload):
        with st.wlock:
            write_frame(conn, typ, payload)

    @staticmethod
    def _retire_superseded(new):
        """Tell each stream the newest attach superseded, then close it (before the new upstream connects, so
        Selkies' own "a new primary client connected" kick cannot race the notice). Bounded: a page that does
        not read is cut off after a second."""
        for old in new.supersedes:
            t = threading.Thread(target=old.notify_superseded, daemon=True)
            t.start()
            t.join(timeout=1.0)
            old.close()

    def _upstream(self, sess, path, protocols):
        cfg = self.b.cfg
        sock_path_ = sock_path(cfg, sess.run_uid, sess.app)
        pw = _read_secret(secret_file(cfg, sess.run_uid, sess.app), cfg.secret_uid)
        if os.path.islink(sock_path_) or not stat.S_ISSOCK(os.lstat(sock_path_).st_mode):
            raise ValueError("not a socket")
        up = socket.socket(socket.AF_UNIX)
        try:
            up.settimeout(15)
            up.connect(sock_path_)
            verify_upstream_peer(up, sess.run_uid)              # BEFORE a single byte (the password) is sent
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
        except BaseException:
            up.close()
            raise

    def _up(self, conn, up, st):                                # browser -> selkies
        cfg = self.b.cfg
        rtc = self.b.stream_transport(st) == "webrtc"
        try:
            while not st.closed:
                fr = read_frame(conn, idle=None, frame_deadline=cfg.frame_deadline)
                if fr is None:
                    return
                typ, p = fr
                if st.draining:                                 # the upstream is gone: nothing to send it to
                    continue
                if typ in (1, 2):
                    if typ == 1 and rtc and b"ice-pwd" in p:
                        self.b.webrtc_client_pwd(st, p.decode("utf-8", "replace"))
                    if typ == 1 and is_input(p):
                        self.b.note_input(st)
                    up.sendall(ws_frame(typ, p))
        except Exception:                                       # noqa: BLE001 -- a bad frame closes the stream, nothing more
            return
        finally:
            st.close()

    def _down(self, up, conn, st):                              # selkies -> browser
        rd = WsReader(up)
        upstream_gone = False
        rtc = self.b.stream_transport(st) == "webrtc"
        try:
            while not st.closed:
                m = rd.read()
                if m is None:
                    upstream_gone = True
                    break
                op, p = m
                if op in (1, 2):
                    if rtc and op == 1 and b"ice-ufrag" in p:           # the server's SDP: register its ICE credentials with the forwarder FIRST
                        if not self.b.webrtc_register(st, p.decode("utf-8", "replace")):
                            break
                    self._write(st, conn, op, p)
                elif op == 9:
                    up.sendall(ws_frame(10, p))
                elif op == 8:
                    upstream_gone = True
                    break
        except Exception:                                       # noqa: BLE001 -- protocol error / reset: close cleanly
            upstream_gone = not st.closed
        finally:
            if st.superseded:                                   # Selkies dropped us first: still say why
                st.notify_superseded()
            elif upstream_gone and not st.closed and self.b.is_app_stream(st):
                # An APPLICATION's Selkies stream dropped. Either the application ended (its launcher stops the unit and the
                # sweeper ends the session within seconds, which sends the explicit target-closed event on THIS stream first) or
                # the stream merely dropped (the page then reconnects). The connection is held open for a bounded time to learn
                # which; nothing is inferred from the drop itself.
                st.draining = True
                self.b.check_app_gone(st)
                st.target_event.wait(self.DRAIN_WAIT)
            st.close()


# Client->server Selkies messages that are REAL user input: mouse (m, m2), key down/up (kd, ku), gamepad button/axis
# (js,b / js,a). Touch arrives as mouse messages. NOT input, so never counted: kr (key reset), kh (key heartbeat),
# js,h (gamepad heartbeat), js,c / js,d (connect), p (pointer-lock), _f / _l / _stats* / pong (stats and pings),
# r / vb / ab / cw / cws / co (resize, bitrate, clipboard, settings).
_INPUT_PREFIXES = (b"m,", b"m2,", b"kd,", b"ku,", b"js,b,", b"js,a,")


def is_input(payload):
    return payload.startswith(_INPUT_PREFIXES)


def _read_secret(path, owner_uid):
    """The upstream password: a root-owned file in a root-owned directory, never a symlink, not
    group/other writable. Read at attach so a restarted unit's new password is always the one used."""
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
    ap = argparse.ArgumentParser(description="edy-rdp Selkies broker")
    ap.add_argument("--socket", default="/run/edy-rdp/selkies.sock")
    ap.add_argument("--log-level", default=os.environ.get("EDY_RDP_LOG_LEVEL", "INFO"))
    a = ap.parse_args(argv)
    logging.basicConfig(level=getattr(logging, a.log_level.upper(), logging.INFO),
                        format="%(levelname)s %(name)s %(message)s", stream=sys.stderr)
    cfg = Config.from_env()
    cfg.broker_socket = a.socket
    broker = Broker(cfg)
    log.info("selkies broker up: key ttl %ds, idle ttl %ds, uid range %d-%d, relay uid %s, selkies %s",
             cfg.key_ttl, cfg.idle_ttl, cfg.uid_min, cfg.uid_max, cfg.relay_uid,
             broker.sysd.installed_version() or "not installed")
    log.info("idle timers: login %ds, companion %ds (private %ds, personal %ds: parsed, no effect until the container desktops), "
             "warning %ds before cleanup (clamped to half a timer)",
             cfg.ttl_for("login"), cfg.ttl_for("companion"), cfg.ttl_for("private"), cfg.ttl_for("personal"), cfg.idle_warn)
    log.info("timers: input-idle login %ds companion %ds, max lifetime login %ds companion %ds (0 = off); caps: disconnected %ds, "
             "input-idle %ds, lifetime %ds (0 = none); Keep Running %s; sessions file %s",
             cfg.input_ttl_for("login"), cfg.input_ttl_for("companion"), cfg.life_for("login"), cfg.life_for("companion"),
             cfg.max_disconnected, cfg.max_input_idle, cfg.max_lifetime, "allowed" if cfg.allow_keep_running else "NOT allowed",
             cfg.sessions_file)
    log.info("applications: at most %d per user, window manager %s (openbox %s, matchbox %s), catalog %s",
             cfg.max_apps, cfg.app_wm, "installed" if broker.wm_available("openbox") else "not installed",
             "installed" if broker.wm_available("matchbox") else "not installed", cfg.catalog_dir)
    if cfg.limits_error:
        log.error("REFUSING to start desktops until this is fixed: %s", cfg.limits_error)
    else:
        log.info("limits: CPUQuota=%s MemoryMax=%s TasksMax=%s", cfg.cpu_quota or "(none)", cfg.memory_max, cfg.tasks_max)
    try:
        broker.sysd.reconcile()
        broker.restore()
    except Exception:                                           # noqa: BLE001
        log.exception("reconcile failed")
    Server(broker, _listener(a.socket)).serve_forever()


if __name__ == "__main__":
    main()
