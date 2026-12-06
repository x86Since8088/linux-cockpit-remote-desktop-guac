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
import os
import pwd
import re
import secrets
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
import urllib.parse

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
USER_UNIT = "edy-rdp-selkies.service"       # a USER unit, run in the user's own systemd user manager
DEFAULT_TASKS_MAX = "16384"
BASIC_USER = "edy"
RELAY_USER = "edy-relay"
MODES = ("login", "companion")              # desktop modes: the user's own login, or the separate companion account
COMPANION_SUFFIX = "-selkies"
COMPANION_FILE = "/etc/edy-rdp/companions"                  # root 0644: "<uid> <companion-uid> <companion-name>"
COMPANION_DISABLED_FILE = "/etc/edy-rdp/companions.disabled"  # same format: disabled companions that may be re-enabled
COMPANION_NAME_RE = re.compile(r"^[a-z_][a-z0-9_-]*\Z")
COMPANION_GPU_GROUPS = ("render", "video")
# A companion must never be a member of these, and a user whose MAIN group is one of them cannot have a companion.
COMPANION_FORBIDDEN_GROUPS = ("root", "sudo", "adm", "wheel", "admin", "shadow", "disk", "docker", "lxd", "cockpit-guac-rdp")
SHARED_NAME = "Remote-Shared"
_PATH_RE = re.compile(r"^/api/websockets(\?[A-Za-z0-9_.=&%~-]{0,256})?\Z")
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
        self.idle_ttl = 900.0           # seconds a session with no stream and no key activity lives
        self.start_timeout = 45.0
        self.fail_max = 8               # denied attempts per uid ...
        self.fail_window = 60.0         # ... in this window ...
        self.lockout = 60.0             # ... lock the uid out for this long
        self.issue_max = 30             # SUCCESSFUL issue+renew per uid ...
        self.issue_window = 60.0        # ... in this window
        self.start_interval = 2.0       # minimum seconds between start requests of one uid
        self.probe_cache = 5.0          # seconds installed_version() is cached
        self.max_streams_per_uid = 4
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
        self.companion_interval = 5.0   # minimum seconds between companion-enable requests of one uid
        self.forbidden_groups = COMPANION_FORBIDDEN_GROUPS
        self.__dict__.update(kw)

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
        cpu, mem, tasks, err = parse_limits(env)
        return cls(key_ttl=max(30.0, f("EDY_RDP_SELKIES_AUTH_TTL", 600)),
                   idle_ttl=max(60.0, f("EDY_RDP_SELKIES_IDLE_TTL", 900)),
                   selkies_bin=env.get("EDY_RDP_SELKIES_BIN") or "/opt/selkies/bin/selkies",
                   web_dir=env.get("EDY_RDP_SELKIES_WEB") or None,
                   cpu_quota=cpu, memory_max=mem, tasks_max=tasks, limits_error=err,
                   start_helper=env.get("EDY_RDP_SELKIES_START") or START_HELPER,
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


def sock_path(cfg, uid):
    """The Selkies socket of `uid`: inside that user's own runtime directory."""
    return os.path.join(cfg.sock_dir, str(uid), SOCK_NAME)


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


class Systemd:
    """The only place the broker runs a program. Fixed argv, a numeric uid, short timeouts."""

    def __init__(self, cfg):
        self.cfg = cfg
        self._last = {}                 # uid -> identity of the last answering listener
        self._miss = {}                 # uid -> consecutive missed probes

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

    def _helper(self, phase, uid):
        r = self._run(self.cfg.start_helper, phase, str(uid), timeout=30)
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

    def reconcile(self):
        """At broker start: a marker whose desktop is gone (reboot, crash) is a linger nobody owns: undo it."""
        try:
            names = os.listdir(self.cfg.state_dir)
        except OSError:
            return
        for n in names:
            m = re.match(r"^linger-([0-9]+)\Z", n)
            if m and not self._probe(int(m.group(1))):
                self.release_manager(int(m.group(1)))

    def limits_requested(self):
        """True when the operator set a limit (the shipped defaults are best effort; a set limit is not)."""
        return bool(self.cfg.cpu_quota) or self.cfg.memory_max != "infinity" or self.cfg.tasks_max != DEFAULT_TASKS_MAX

    # -- liveness -----------------------------------------------------------------
    def _probe(self, uid):
        """Identity "pid:starttime" of the process listening on the user's Selkies socket, or None. It must be
        a socket (not a link) whose listener is the session uid (SO_PEERCRED, the same rule as every attach)."""
        path = sock_path(self.cfg, uid)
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

    def state(self, uid):
        """(active, identity). Cheap and session-free (the sweeper asks every 2 s, and `systemctl -M` would open a
        login session each time): the desktop is alive while its listener answers. One missed answer is not
        the end of a session: three in a row are."""
        ident = self._probe(uid)
        if ident:
            self._last[uid] = ident
            self._miss[uid] = 0
            return True, ident
        self._miss[uid] = self._miss.get(uid, 0) + 1
        if self._miss[uid] < 3 and uid in self._last:
            return True, self._last[uid]
        self._last.pop(uid, None)
        return False, ""

    # -- start / stop -------------------------------------------------------------
    def start(self, uid):
        """Prepare the password files, make sure the user's manager runs, apply the limits and start the user unit."""
        try:
            if self.cfg.limits_error:
                return False
            if not self._ensure_manager(uid):
                log.warning("the user manager of uid %d did not come up", uid)
                self.stop(uid)                       # undo a linger we enabled
                return False
            if not self._helper("prepare", uid):
                self.stop(uid)
                return False
            lim = ["CPUQuota=" + self.cfg.cpu_quota, "MemoryMax=" + self.cfg.memory_max, "TasksMax=" + self.cfg.tasks_max]
            r = self._user_ctl(uid, "set-property", "--runtime", USER_UNIT, *lim, timeout=30)
            if r.returncode != 0 and self.limits_requested():
                log.warning("could not apply the configured limits: %s", (r.stderr or "").strip()[:200])
                self.stop(uid)
                return False
            self._user_ctl(uid, "reset-failed", USER_UNIT, timeout=15)
            r = self._user_ctl(uid, "start", USER_UNIT, timeout=self.cfg.start_timeout + 15)
            if r.returncode != 0:
                log.warning("starting %s failed: %s", USER_UNIT, (r.stderr or "").strip()[:200])
                self.stop(uid)
                return False
            self._miss[uid] = 0
            return True
        except (OSError, ValueError, subprocess.SubprocessError, KeyError) as e:
            log.warning("start failed: %s", e)
            self.stop(uid)
            return False

    def stop(self, uid):
        try:
            self._user_ctl(uid, "stop", USER_UNIT, timeout=60)
        except (OSError, ValueError, subprocess.SubprocessError, KeyError):
            pass
        self._last.pop(uid, None)
        self._miss.pop(uid, None)
        try:
            self._helper("cleanup", uid)
            self.release_manager(uid)
        except (OSError, subprocess.SubprocessError):
            pass


# --------------------------------------------------------------------------- companion accounts

def companion_name_for(user_name):
    """`<user>-selkies`, or None when the result is not a valid, <= 32 character account name."""
    if not isinstance(user_name, str):
        return None
    n = user_name + COMPANION_SUFFIX
    return n if len(n) <= 32 and COMPANION_NAME_RE.match(n) else None


def read_mapping(path, owner_uid=0):
    """{uid: (companion_uid, name)} from a mapping file. The file is trusted only when it is a regular file
    owned by `owner_uid` (root) and not group/other writable; anything else reads as EMPTY. Malformed lines,
    duplicates and self-mappings are ignored."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return {}
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o022 or st.st_uid != owner_uid:
            log.warning("ignoring %s: wrong owner or mode", path)
            return {}
        text = os.read(fd, 1 << 20).decode("utf-8", "replace")
    finally:
        os.close(fd)
    out, seen = {}, set()
    for line in text.splitlines():
        p = line.split()
        if len(p) != 3 or p[0].startswith("#") or not (p[0].isdigit() and p[1].isdigit()) \
           or not COMPANION_NAME_RE.match(p[2]) or len(p[2]) > 32:
            continue
        u, c = int(p[0]), int(p[1])
        if u == c or u in out or c in seen:
            continue
        out[u] = (c, p[2])
        seen.add(c)
    return out


def write_mapping(path, entries):
    """Atomically replace the mapping file (root, 0644): temp file in the same directory, fsync, rename."""
    d = os.path.dirname(path)
    os.makedirs(d, mode=0o755, exist_ok=True)
    body = "# edy-rdp Selkies companion accounts: <uid> <companion-uid> <companion-name>\n" + "".join(
        "%d %d %s\n" % (u, c, n) for u, (c, n) in sorted(entries.items()))
    tmp = "%s.new.%d" % (path, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
    try:
        os.fchmod(fd, 0o644)
        os.write(fd, body.encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def _atomic_write(path, text, mode):
    tmp = "%s.new.%d" % (path, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, mode)
    try:
        os.fchmod(fd, mode)
        os.write(fd, text.encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


class Companions:
    """The companion accounts: names, the mapping files, provisioning. Every program it runs goes through
    self._run and every ownership change through _fchown/_lchown, so tests run unprivileged with fakes.
    A companion is created ONLY by enable() (a broker op from the Cockpit Remote Desktop UI). Its password is
    random, generated here with `secrets`, handed to chpasswd on stdin and then forgotten: it is never logged,
    stored, returned or placed in an argument list."""

    def __init__(self, cfg, run=None):
        self.cfg = cfg
        self._lock = threading.RLock()
        self._run_fn = run
        self.last_home_link = "skipped"

    # -- the only places that run programs / change owners --------------------------------------
    def _run(self, argv, input=None, timeout=60):
        if self._run_fn is not None:
            return self._run_fn(argv, input=input, timeout=timeout)
        return subprocess.run(argv, input=input, capture_output=True, text=True, timeout=timeout)

    def _ok(self, argv, input=None, timeout=60):
        try:
            return self._run(argv, input=input, timeout=timeout).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def _fchown(self, fd, uid, gid):
        os.fchown(fd, uid, gid)

    def _lchown(self, path, uid, gid):
        os.lchown(path, uid, gid)

    # -- mapping files ----------------------------------------------------------------------------
    def _active(self):
        return read_mapping(self.cfg.companions_file, self.cfg.secret_uid)

    def _disabled(self):
        return read_mapping(self.cfg.companions_disabled_file, self.cfg.secret_uid)

    def _live(self, ent):
        """The mapped (uid, name) entry only while the account still exists under that name and uid."""
        try:
            pw = self.cfg.getpwnam(ent[1])
        except KeyError:
            return False
        return pw.pw_uid == ent[0] and self.cfg.uid_ok(ent[0])

    def active_for(self, uid):
        """(companion_uid, name) of the ENABLED companion mapped to `uid`, or None."""
        ent = self._active().get(uid)
        return ent if ent and self._live(ent) else None

    def owner_of(self, cuid):
        """The real user a companion account belongs to (it must be mapped and enabled), else None."""
        for u, ent in self._active().items():
            if ent[0] == cuid and self._live(ent):
                return u
        return None

    # -- status ------------------------------------------------------------------------------------
    def _user(self, uid):
        try:
            pw = self.cfg.getpwuid(uid)
        except KeyError:
            return None, None
        return pw, companion_name_for(pw.pw_name)

    def main_group(self, pw):
        try:
            return self.cfg.getgrgid(pw.pw_gid).gr_name
        except KeyError:
            return None

    def shared_path(self, pw):
        return os.path.join(pw.pw_dir, SHARED_NAME)

    def status(self, uid):
        pw, name = self._user(uid)
        out = {"ok": True, "exists": False, "name": name, "uid": None, "mapped": False, "shared_dir": None,
               "group": self.main_group(pw) if pw else None, "disabled": False, "collision": False}
        if pw is None or name is None:
            out["reason"] = "bad-name"
            return out
        try:
            cpw = self.cfg.getpwnam(name)
            out["exists"], out["uid"] = True, cpw.pw_uid
        except KeyError:
            cpw = None
        act, dis = self._active().get(uid), self._disabled().get(uid)
        if cpw is not None:
            out["mapped"] = bool(act and act == (cpw.pw_uid, name))
            out["disabled"] = bool(dis and dis == (cpw.pw_uid, name) and not out["mapped"])
            out["collision"] = not out["mapped"] and not out["disabled"]
        sp = self.shared_path(pw)
        try:
            if stat.S_ISDIR(os.lstat(sp).st_mode):
                out["shared_dir"] = sp
        except OSError:
            pass
        return out

    # -- enable ------------------------------------------------------------------------------------
    def _groups_of(self, name, gid):
        names = set()
        try:
            for g in self.cfg.getgrouplist(name, gid):
                try:
                    names.add(self.cfg.getgrgid(g).gr_name)
                except KeyError:
                    pass
        except OSError:
            pass
        return names

    def _forbidden(self):
        return set(self.cfg.forbidden_groups) | {self.cfg.admin_group}

    def enable(self, uid):
        """Provision (idempotently) and map the companion of `uid`. Returns {"ok": True, ...status, "steps": {...}}
        or {"ok": False, "error": <code>}. Steps that are optional (AccountsService, sshd, shared folder) are
        reported, never fatal."""
        with self._lock:
            pw, name = self._user(uid)
            if pw is None or name is None:
                return {"ok": False, "error": "bad-name"}
            mg = self.main_group(pw)
            if mg is None or pw.pw_gid == 0 or pw.pw_gid < self.cfg.uid_min or mg in self._forbidden():
                return {"ok": False, "error": "main-group-unsuitable"}
            act, dis = self._active(), self._disabled()
            mine = act.get(uid) or dis.get(uid)
            was_disabled = uid not in act and uid in dis
            try:
                cpw = self.cfg.getpwnam(name)
            except KeyError:
                cpw = None
            steps = {}
            created = False
            if cpw is not None:
                # The name is taken. Only an account WE mapped for this very user may be used; never adopt.
                if not mine or mine != (cpw.pw_uid, name) or not self.cfg.uid_ok(cpw.pw_uid):
                    return {"ok": False, "error": "name-collision"}
                bad = (self._groups_of(name, cpw.pw_gid) & self._forbidden())
                if bad:
                    return {"ok": False, "error": "unsafe-groups"}
                steps["account"] = "exists"
            else:
                if mine:                                    # a stale entry: the account was deleted by hand
                    act.pop(uid, None); dis.pop(uid, None)
                groups = [mg] + [g for g in COMPANION_GPU_GROUPS if self._group_exists(g)]
                if not self._ok(["useradd", "--create-home", "--user-group", "--shell", "/bin/bash",
                                 "--comment", "Selkies companion of %s" % pw.pw_name,
                                 "--groups", ",".join(groups), name]):
                    return {"ok": False, "error": "useradd-failed"}
                created = True
                try:
                    cpw = self.cfg.getpwnam(name)
                    if cpw.pw_uid == uid or not self.cfg.uid_ok(cpw.pw_uid):
                        raise ValueError("unusable uid")
                    act[uid] = (cpw.pw_uid, name)
                    write_mapping(self.cfg.companions_file, act)
                except (KeyError, ValueError, OSError) as e:
                    log.warning("companion for uid %d: mapping failed (%s), rolling back", uid, e)
                    self._ok(["userdel", "--remove", name])
                    return {"ok": False, "error": "mapping-failed"}
                steps["account"] = "created"
            if not created:
                self._ok(["usermod", "--append", "--groups",
                          ",".join([mg] + [g for g in COMPANION_GPU_GROUPS if self._group_exists(g)]), name])
            if created or was_disabled:
                # random password, never shown: stdin only
                pwd_ = secrets.token_urlsafe(32)
                ok = self._ok(["chpasswd"], input="%s:%s\n" % (name, pwd_))
                pwd_ = None
                if not ok:
                    if created:
                        act.pop(uid, None)
                        try:
                            write_mapping(self.cfg.companions_file, act)
                        except OSError:
                            pass
                        self._ok(["userdel", "--remove", name])
                    return {"ok": False, "error": "chpasswd-failed"}
                steps["password"] = "randomized"
                if was_disabled:
                    self._ok(["usermod", "--unlock", name])
                    act[uid] = dis.pop(uid)
                    try:
                        write_mapping(self.cfg.companions_file, act)
                        write_mapping(self.cfg.companions_disabled_file, dis)
                    except OSError:
                        return {"ok": False, "error": "mapping-failed"}
            steps["accountsservice"] = self._hide_from_greeter(name)
            steps["ssh"] = self._ssh_deny()
            steps["shared"], steps["link"] = self._shared_folder(uid, pw, mg, name)
            steps["home_link"] = getattr(self, "last_home_link", "skipped")
            out = self.status(uid)
            out["created"] = created
            out["steps"] = steps
            return out

    def _group_exists(self, g):
        try:
            self.cfg.getgrnam(g)
            return True
        except KeyError:
            return False

    def _hide_from_greeter(self, name):
        d = self.cfg.accounts_dir
        if not os.path.isdir(d):
            return "skipped: no AccountsService directory"
        try:
            _atomic_write(os.path.join(d, name), "[User]\nSystemAccount=true\n", 0o600)
        except OSError as e:
            return "skipped: %s" % e.strerror
        return "ok"

    def _sshd_includes_dropins(self):
        try:
            with open(self.cfg.sshd_config) as fh:
                for line in fh:
                    t = line.strip()
                    if t.startswith("Include") and "sshd_config.d" in t:
                        return True
        except OSError:
            pass
        return False

    def _ssh_deny(self):
        """DenyUsers for every companion (enabled or disabled), in a drop-in; only when the directory exists and is
        included. `sshd -t` must pass: otherwise the previous state is restored and the step is skipped."""
        d = self.cfg.sshd_dir
        if not os.path.isdir(d):
            return "skipped: no sshd_config.d"
        if not self._sshd_includes_dropins():
            return "skipped: sshd_config does not include sshd_config.d"
        names = sorted({n for _, n in list(self._active().values()) + list(self._disabled().values())})
        path = os.path.join(d, "00-edy-rdp-selkies-companions.conf")
        try:
            with open(path) as fh:
                old = fh.read()
        except OSError:
            old = None
        new = "# written by edy-rdp (Selkies companion accounts); do not edit\nDenyUsers %s\n" % " ".join(names)
        if old == new:
            return "ok"
        try:
            _atomic_write(path, new, 0o644)
        except OSError as e:
            return "skipped: %s" % e.strerror
        if not self._ok(["sshd", "-t"]):
            try:
                if old is None:
                    os.unlink(path)
                else:
                    _atomic_write(path, old, 0o644)
            except OSError:
                pass
            return "skipped: sshd -t rejected it (rolled back)"
        for svc in ("ssh", "sshd"):
            if self._ok(["systemctl", "reload", svc], timeout=30):
                break
        return "ok"

    def _shared_folder(self, uid, pw, group, cname):
        """~/Remote-Shared (group = the user's main group, 2770, default ACL g::rwx), created only if missing, and a
        symlink in the companion's home. The user's home itself is never chmod'ed. Returns (folder, link) step words."""
        home = pw.pw_dir
        try:
            hst = os.lstat(home)
            if not stat.S_ISDIR(hst.st_mode) or hst.st_uid != uid or not os.path.isabs(home):
                return "skipped: home is not the user's own directory", "skipped"
        except OSError:
            return "skipped: no home directory", "skipped"
        path = self.shared_path(pw)
        step = "exists"
        try:
            try:
                os.mkdir(path, 0o700)
                made = True
            except FileExistsError:
                made = False
            if made:
                fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
                try:
                    self._fchown(fd, uid, pw.pw_gid)
                    os.fchmod(fd, 0o2770)
                    self._run_acl(fd)
                finally:
                    os.close(fd)
                step = "created"
            elif os.path.islink(path) or not os.path.isdir(path):
                return "skipped: %s exists and is not a directory" % SHARED_NAME, "skipped"
        except OSError as e:
            return "skipped: %s" % (e.strerror or e), "skipped"
        try:
            cpw = self.cfg.getpwnam(cname)
        except KeyError:
            return step, "skipped: companion account not found"
        link = self._link(cpw, os.path.join(cpw.pw_dir, SHARED_NAME), path)
        self.last_home_link = self._link(cpw, os.path.join(cpw.pw_dir, "%s-home" % pw.pw_name), pw.pw_dir)
        self._bookmarks(cpw, [(path, SHARED_NAME), (pw.pw_dir, "%s-home" % pw.pw_name)])
        return step, link

    def _link(self, cpw, link, target):
        """A symlink owned by the companion. Never overwrites: anything already at `link` (other than the very same
        link) is left alone and logged."""
        try:
            if os.path.islink(link) and os.readlink(link) == target:
                return "exists"
            if os.path.lexists(link):
                log.warning("companion %s: %s already exists, left alone", cpw.pw_name, link)
                return "skipped: %s already exists in the companion home" % os.path.basename(link)
            os.symlink(target, link)
            self._lchown(link, cpw.pw_uid, cpw.pw_gid)
            return "created"
        except OSError as e:
            return "skipped: %s" % (e.strerror or e)

    def _bookmarks(self, cpw, items):
        """GTK bookmarks (file pickers, file managers) for the companion's links; a line is added only if missing."""
        d = os.path.join(cpw.pw_dir, ".config", "gtk-3.0")
        f = os.path.join(d, "bookmarks")
        try:
            if os.path.islink(d) or os.path.islink(f):
                return
            os.makedirs(d, mode=0o755, exist_ok=True)
            for p in (os.path.join(cpw.pw_dir, ".config"), d):
                if os.stat(p).st_uid == 0:                         # created by us as root: hand it to the companion
                    self._lchown(p, cpw.pw_uid, cpw.pw_gid)
            try:
                with open(f) as fh:
                    cur = fh.read()
            except FileNotFoundError:
                cur = ""
            add = ""
            for target, label in items:
                line = "file://%s %s" % (urllib.parse.quote(target), label)
                if not any(l.split(" ")[0] == line.split(" ")[0] for l in cur.splitlines()):
                    add += line + "\n"
            if add:
                if cur and not cur.endswith("\n"):
                    cur += "\n"
                _atomic_write(f, cur + add, 0o644)
                self._lchown(f, cpw.pw_uid, cpw.pw_gid)
        except OSError as e:
            log.warning("companion %s: bookmarks skipped: %s", cpw.pw_name, e)

    def _run_acl(self, fd):
        """Default ACL g::rwx on the folder, addressed through the open descriptor (no path race)."""
        try:
            r = subprocess.run(["setfacl", "-d", "-m", "g::rwx", "/proc/self/fd/%d" % fd], capture_output=True,
                               text=True, timeout=30, pass_fds=(fd,)) if self._run_fn is None else \
                self._run_fn(["setfacl", "-d", "-m", "g::rwx", "/proc/self/fd/%d" % fd], input=None, timeout=30)
            if r.returncode != 0:
                log.warning("setfacl on the shared folder failed")
        except (OSError, subprocess.SubprocessError):
            log.warning("setfacl on the shared folder failed")

    # -- the broker's own socket: the companion may use it for `list`/`stop` (Log off), nothing else ----------
    def grant_broker_access(self, cuid):
        """The companion is NOT in the cockpit-guac-rdp group (it never may be), so the socket group does not let it
        in. An ACL for that ONE uid does: traverse /run/edy-rdp, rw on the socket. The broker still limits a
        companion caller to list/stop of its own desktop."""
        sock = self.cfg.broker_socket
        ok = self._ok(["setfacl", "-m", "u:%d:x" % cuid, os.path.dirname(sock)], timeout=15)
        ok = self._ok(["setfacl", "-m", "u:%d:rw" % cuid, sock], timeout=15) and ok
        if not ok:
            log.warning("could not grant companion uid %d access to the broker socket (Log off will not work)", cuid)
        return ok

    def revoke_broker_access(self, cuid):
        sock = self.cfg.broker_socket
        self._ok(["setfacl", "-x", "u:%d" % cuid, sock], timeout=15)
        self._ok(["setfacl", "-x", "u:%d" % cuid, os.path.dirname(sock)], timeout=15)

    # -- disable -----------------------------------------------------------------------------------
    def disable(self, uid):
        """Lock the password and move the mapping to the disabled file. The account and its home are KEPT."""
        with self._lock:
            act, dis = self._active(), self._disabled()
            ent = act.get(uid)
            if ent is None:
                if uid in dis:
                    return {"ok": True, "already": True}
                return {"ok": False, "error": "not-mapped"}
            self._ok(["usermod", "--lock", ent[1]])
            self.revoke_broker_access(ent[0])
            act.pop(uid)
            dis[uid] = ent
            try:
                write_mapping(self.cfg.companions_disabled_file, dis)
                write_mapping(self.cfg.companions_file, act)
            except OSError:
                return {"ok": False, "error": "mapping-failed"}
            return {"ok": True, "already": False}


class Session:
    """One running Selkies desktop (a unit invocation) of one owner and mode."""
    __slots__ = ("uid", "gen", "invocation", "started", "last_active", "public", "mode", "run_uid")

    def __init__(self, uid, gen, invocation, now, public, mode="login", run_uid=None):
        # uid = the OWNER (the real user who asked); run_uid = the account the desktop runs as
        # (the same uid in "login" mode, the companion's uid in "companion" mode).
        self.uid, self.gen, self.invocation = uid, gen, invocation
        self.mode = mode
        self.run_uid = uid if run_uid is None else run_uid
        self.started = self.last_active = now
        self.public = public


class Stream:
    """A stream slot: reserved by check_attach, bound to its closer once the upstream is connected,
    activated after re-validation. close() is safe from any thread, repeatedly; a close that happens
    BEFORE bind() fires the closer as soon as it is bound."""

    def __init__(self, uid, gen, bridge, closer=None, client=None):
        self.uid, self.gen, self.bridge = uid, gen, bridge
        self.client = client            # the attaching page's random id (not a secret); None = legacy page
        self._closer = closer
        self.closed = False
        self.active = closer is not None
        self.superseded = False         # a newer attach by ANOTHER page of the same uid+session took the desktop
        self.supersedes = []            # (on the newer stream) the older streams it superseded
        self.notifier = None            # callable that writes the `superseded` control frame to this stream's page
        self.wlock = threading.Lock()   # serialises writes to the page's connection (data frames vs the notice)
        self._notified = False
        self._lock = threading.Lock()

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
        self.handles = {}       # HMAC(handle) -> {"uid", "gen"}
        self.keys = {}          # HMAC(key)    -> {"uid", "hsh", "gen", "bridge", "exp"}
        self.streams = []       # reserved + live Stream objects
        self._fails = collections.defaultdict(collections.deque)
        self._locked_until = {}
        self._issues = collections.defaultdict(collections.deque)
        self._last_start = {}
        self._last_companion = {}
        self._probe_cache = None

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

    def probe(self, uid):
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
        comp = self.companions.active_for(uid)
        return {"ok": True, "installed": ver is not None, "version": ver, "client": cver,
                "pinned": PINNED_VERSION, "usable": reason is None, "reason": reason,
                "ttl": int(self.cfg.key_ttl), "session": lives["login"], "sessions": lives,
                "modes": {"login": {"available": True, "reason": None},
                          "companion": {"available": comp is not None,
                                        "reason": None if comp else "no-companion"}}}

    # -- session lifecycle ---------------------------------------------------
    def start(self, uid, mode="login"):
        """Start (idempotently) the caller's own Selkies unit and mint a session handle. mode "login" runs it as
        the caller; "companion" runs it as the caller's mapped companion account (one desktop per user and mode)."""
        if mode not in MODES:
            return self._fail(uid, "start", why="mode")
        if not self.cfg.uid_ok(uid):
            return self._fail(uid, "start", why="uid-policy")
        run_uid = uid
        if mode == "companion":
            comp = self.companions.active_for(uid)
            if comp is None:
                self.audit("start", uid, "unavailable", reason="no-companion", mode=mode)
                return {"ok": False, "error": "unavailable", "reason": "no-companion"}
            run_uid = comp[0]
        with self._lock:
            if self._locked(uid):
                return dict(DENIED)
            last = self._last_start.get((uid, mode))
            if last is not None and self.now() - last < self.cfg.start_interval:
                self.audit("start", uid, "unavailable", reason="throttled")
                return {"ok": False, "error": "unavailable", "reason": "throttled"}
            self._last_start[(uid, mode)] = self.now()
        pr = self.probe(uid)
        if not pr.get("usable"):
            self.audit("start", uid, "unavailable", reason=pr.get("reason"))
            return {"ok": False, "error": "unavailable", "reason": pr.get("reason")}
        with self._start_locks[run_uid]:
            active, inv = self.sysd.state(run_uid)
            if not active:
                if mode == "companion":
                    self.companions.grant_broker_access(run_uid)   # so its Log off button can reach us
                if not self.sysd.start(run_uid):
                    self.audit("start", uid, "unavailable", reason="start-failed")
                    return {"ok": False, "error": "unavailable", "reason": "start-failed"}
                ready = self._wait_ready(run_uid)               # the socket first: state() is "the listener answers"
                active, inv = self.sysd.state(run_uid)
                if not ready or not active:
                    self.sysd.stop(run_uid)
                    self.audit("start", uid, "unavailable", reason="not-ready")
                    return {"ok": False, "error": "unavailable", "reason": "not-ready"}
            with self._lock:
                gen_old = self.by_uid.get((uid, mode))
                sess = self.sessions.get(gen_old) if gen_old else None
                if sess and sess.invocation != inv:     # the unit restarted: nothing of the old one survives
                    self._end_locked(sess, "restarted")
                    sess = None
                if sess is None:
                    gen = base64.urlsafe_b64encode(os.urandom(12)).decode()
                    sess = Session(uid, gen, inv, self.now(), self._public(gen), mode, run_uid)
                    self.sessions[gen] = sess
                    self.by_uid[(uid, mode)] = gen
                handle = secrets.token_urlsafe(32)
                self.handles[self.H(handle)] = {"uid": uid, "gen": sess.gen}
                mine = [h for h, v in self.handles.items() if v["uid"] == uid]
                for h in mine[:-self.cfg.max_handles_per_uid]:
                    self._drop_handle_locked(h)
                sess.last_active = self.now()
            self.audit("start", uid, "ok", pub=sess.public, mode=mode)
            return {"ok": True, "session": handle, "public": sess.public, "ttl": int(self.cfg.key_ttl), "mode": mode}

    def _wait_ready(self, uid):
        path = sock_path(self.cfg, uid)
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
                    self._end_locked(sess, "stopped")
            self.sysd.stop(who)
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

    def list(self, uid, admin, companion=False):
        with self._lock:
            now = self.now()
            rows = []
            for s in self.sessions.values():
                if admin or s.uid == uid or (companion and s.run_uid == uid and s.mode == "companion"):
                    rows.append({"public": s.public, "uid": s.uid, "run_uid": s.run_uid, "mode": s.mode,
                                 "since": int(s.started),
                                 "streams": sum(1 for x in self.streams if x.gen == s.gen and x.active and not x.closed),
                                 "idle": int(now - s.last_active)})
        return {"ok": True, "sessions": rows}

    def _drop_handle_locked(self, hh):
        self.handles.pop(hh, None)
        for kh in [k for k, v in self.keys.items() if v["hsh"] == hh]:
            self.keys.pop(kh, None)

    def _end_locked(self, sess, why):
        """Revoke every handle, key and stream (reserved or live) of one session."""
        self.sessions.pop(sess.gen, None)
        if self.by_uid.get((sess.uid, sess.mode)) == sess.gen:
            self.by_uid.pop((sess.uid, sess.mode), None)
        for hh in [h for h, v in self.handles.items() if v["gen"] == sess.gen]:
            self._drop_handle_locked(hh)
        for kh in [k for k, v in self.keys.items() if v["gen"] == sess.gen]:
            self.keys.pop(kh, None)
        for st in [s for s in self.streams if s.gen == sess.gen]:
            st.close()
        self.streams = [s for s in self.streams if not s.closed]
        self.audit("session-end", sess.uid, "ok", pub=sess.public, why=why)

    # -- companion account (owner-keyed by SO_PEERCRED; a user can only act on their OWN companion) -----------
    # ADMIN GATE: none beyond the broker's uid policy (cockpit-guac-rdp member, real login account). The
    # "Proving administrator mode" proof lives in the relay's in-memory token table, which the broker cannot
    # verify; no new scheme was invented. See docs/SELKIES.md, "Separate account".
    def companion_status(self, uid):
        if not self.cfg.uid_ok(uid):
            return self._fail(uid, "companion-status", count=False, why="uid-policy")
        return self.companions.status(uid)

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
        r = self.companions.enable(uid)
        if r.get("ok"):
            self.audit("companion-enable", uid, "ok", name=r.get("name"), created=r.get("created"))
        else:
            self.audit("companion-enable", uid, "refused", reason=r.get("error"))
        return r

    def companion_disable(self, uid):
        """Stop the caller's companion desktop, lock the password, unmap. The account and its home are KEPT."""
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
                    sess = self.sessions.get(self.by_uid.get((uid, "companion")))
                    if sess:
                        self._end_locked(sess, "disabled")
                self.sysd.stop(cuid)
        r = self.companions.disable(uid)
        self.audit("companion-disable", uid, "ok" if r.get("ok") else "refused", reason=r.get("error"))
        if r.get("ok"):
            r = dict(r, **self.companions.status(uid))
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

    def check_attach(self, uid, bridge, key, path, protocols, client=None, mode=None):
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
            if rec is None or not isinstance(path, str) or not _PATH_RE.match(path) \
               or not isinstance(protocols or "", str) or not _PROTO_RE.match(protocols or "") \
               or (mode is not None and sess.mode != mode):
                return None, None, self._fail(uid, "attach")
            if sum(1 for s in self.streams if s.uid == uid and not s.closed) >= self.cfg.max_streams_per_uid:
                return None, None, self._fail(uid, "attach", why="stream-limit")
            if not isinstance(client, str) or not _CLIENT_RE.match(client):
                client = None
            st = Stream(uid, sess.gen, tuple(bridge), client=client)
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
            active, inv = self.sysd.state(s.run_uid)
            with self._lock:
                if s.gen not in self.sessions:
                    continue
                if not active or inv != s.invocation:
                    self._end_locked(s, "unit-gone")
                    continue
                if any(x.gen == s.gen and not x.closed for x in self.streams):
                    s.last_active = self.now()
                    continue
                if self.now() - s.last_active < self.cfg.idle_ttl:
                    continue
            # idle: stop it UNDER the uid's start lock and re-check, so a start() that mints a new handle
            # between the check above and the stop below cannot have its unit killed from under it
            with self._start_locks[s.run_uid]:
                with self._lock:
                    cur = self.sessions.get(s.gen)
                    if cur is not s or any(x.gen == s.gen and not x.closed for x in self.streams) \
                       or self.now() - s.last_active < self.cfg.idle_ttl:
                        continue
                    self._end_locked(s, "idle")
                self.sysd.stop(s.run_uid)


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
            return b.probe(uid)
        if op == "companion-status":
            return b.companion_status(uid)
        if op == "companion-enable":
            return b.companion_enable(uid)
        if op == "companion-disable":
            return b.companion_disable(uid)
        if op == "start":
            return b.start(uid, mode or "login")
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
                                          req.get("client"), req.get("mode") if req.get("mode") in MODES else None)
        if denied:
            ctrl(conn, denied)
            return
        st.notifier = lambda: self._write(st, conn, 0, json.dumps(SUPERSEDED).encode())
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
        sock_path_ = sock_path(cfg, sess.run_uid)
        pw = _read_secret(os.path.join(cfg.secret_dir, "%d.pw" % sess.run_uid), cfg.secret_uid)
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
        try:
            while not st.closed:
                fr = read_frame(conn, idle=None, frame_deadline=cfg.frame_deadline)
                if fr is None:
                    return
                typ, p = fr
                if typ in (1, 2):
                    up.sendall(ws_frame(typ, p))
        except Exception:                                       # noqa: BLE001 -- a bad frame closes the stream, nothing more
            return
        finally:
            st.close()

    def _down(self, up, conn, st):                              # selkies -> browser
        rd = WsReader(up)
        try:
            while not st.closed:
                m = rd.read()
                if m is None:
                    break
                op, p = m
                if op in (1, 2):
                    self._write(st, conn, op, p)
                elif op == 9:
                    up.sendall(ws_frame(10, p))
                elif op == 8:
                    break
        except Exception:                                       # noqa: BLE001 -- protocol error / reset: close cleanly
            pass
        finally:
            if st.superseded:                                   # Selkies dropped us first: still say why
                st.notify_superseded()
            st.close()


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
    if cfg.limits_error:
        log.error("REFUSING to start desktops until this is fixed: %s", cfg.limits_error)
    else:
        log.info("limits: CPUQuota=%s MemoryMax=%s TasksMax=%s", cfg.cpu_quota or "(none)", cfg.memory_max, cfg.tasks_max)
    try:
        broker.sysd.reconcile()
    except Exception:                                           # noqa: BLE001
        log.exception("reconcile failed")
    Server(broker, _listener(a.socket)).serve_forever()


if __name__ == "__main__":
    main()
