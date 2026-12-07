#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
#
# edy_rdp_companion -- the Selkies "Separate account" (companion) accounts: names, the mapping files and the
# provisioning steps. Imported by BOTH the long-running broker (status, mapping reads, the per-start socket ACL)
# and the one-shot helper edy-rdp-selkies-companion (enable / disable), which is the only place that creates or
# locks an account. The broker's own sandbox is therefore NOT widened: the helper runs in its own unit
# (edy-rdp-selkies-companion-enable@<uid>.service / -disable@) with the extra rights provisioning needs.
import grp  # noqa: F401
import json
import logging
import os
import re
import secrets
import stat
import subprocess
import threading
import urllib.parse

log = logging.getLogger("edy-rdp-selkies-broker")

MODES = ("login", "companion")              # desktop modes: the user's own login, or the separate companion account
COMPANION_SUFFIX = "-selkies"
COMPANION_FILE = "/etc/edy-rdp/companions"                  # root 0644: "<uid> <companion-uid> <companion-name>"
COMPANION_DISABLED_FILE = "/etc/edy-rdp/companions.disabled"  # same format: disabled companions that may be re-enabled
COMPANION_NAME_RE = re.compile(r"^[a-z_][a-z0-9_-]*\Z")
COMPANION_GPU_GROUPS = ("render", "video")
# A companion must never be a member of these, and a user whose MAIN group is one of them cannot have a companion.
COMPANION_FORBIDDEN_GROUPS = ("root", "sudo", "adm", "wheel", "admin", "shadow", "disk", "docker", "lxd", "cockpit-guac-rdp")
SHARED_NAME = "Remote-Shared"


def companion_name_for(user_name):
    """`<user>-selkies`, or None when the result is not a valid, <= 32 character account name."""
    if not isinstance(user_name, str):
        return None
    n = user_name + COMPANION_SUFFIX
    return n if len(n) <= 32 and COMPANION_NAME_RE.match(n) else None


def read_mapping(path, owner_uid=0, strict=True):
    """{uid: (companion_uid, name)} from a mapping file. The file is trusted only when it is a regular file
    owned by `owner_uid` (root) and not group/other writable; anything else reads as EMPTY. Malformed lines,
    duplicates and self-mappings are ignored."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return {}
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or (strict and st.st_mode & 0o022) or st.st_uid != owner_uid:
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
                    self._rollback_failed_useradd(name)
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
            steps["home_link"] = self._home_link(uid, pw, name)          # independent of the shared folder
            steps["shared"], steps["link"] = self._shared_folder(uid, pw, mg, name)
            out = self.status(uid)
            out["created"] = created
            out["steps"] = steps
            return out

    def _rollback_failed_useradd(self, name):
        """useradd can fail half way (e.g. exit 12, no home) and leave a passwd/group entry. This runs only on the branch where
        the account did NOT exist before this call, so whatever exists now is ours to remove: never touches a pre-existing account."""
        try:
            self.cfg.getpwnam(name)
        except KeyError:
            pass
        else:
            self._ok(["userdel", "--remove", name])
        if self._group_exists(name):
            self._ok(["groupdel", name])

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

    def _home_ok(self, uid, pw):
        try:
            hst = os.lstat(pw.pw_dir)
            return stat.S_ISDIR(hst.st_mode) and hst.st_uid == uid and os.path.isabs(pw.pw_dir)
        except OSError:
            return False

    def _home_link(self, uid, pw, cname):
        """`<user>-home` in the companion's home -> the real home, plus its bookmark. Independent of the shared folder."""
        if not self._home_ok(uid, pw):
            return "skipped: home is not the user's own directory"
        try:
            cpw = self.cfg.getpwnam(cname)
        except KeyError:
            return "skipped: companion account not found"
        label = "%s-home" % pw.pw_name
        r = self._link(cpw, os.path.join(cpw.pw_dir, label), pw.pw_dir)
        self._bookmarks(cpw, [(pw.pw_dir, label)])
        return r

    def _shared_folder(self, uid, pw, group, cname):
        """~/Remote-Shared (group = the user's main group, 2770, default ACL g::rwx), created only if missing, and a
        symlink + bookmark in the companion's home, but ONLY when the folder is usable. The user's home itself is never
        chmod'ed. A folder this call created and could not finish configuring is removed again (rmdir, only if still the
        empty directory we made), so a half-configured 0700 folder is never left to be skipped as "exists".
        Returns (folder, link) step words."""
        if not self._home_ok(uid, pw):
            return "skipped: home is not the user's own directory", "skipped"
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
                    ident = os.fstat(fd)
                    try:
                        self._fchown(fd, uid, pw.pw_gid)
                        os.fchmod(fd, 0o2770)
                        self._run_acl(fd)
                    except OSError:
                        self._undo_mkdir(path, ident)
                        raise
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
        self._bookmarks(cpw, [(path, SHARED_NAME)])
        return step, link

    @staticmethod
    def _undo_mkdir(path, ident):
        """rmdir `path` only if it is still the very directory we created (same device and inode) and is empty."""
        try:
            st = os.lstat(path)
            if stat.S_ISDIR(st.st_mode) and (st.st_dev, st.st_ino) == (ident.st_dev, ident.st_ino):
                os.rmdir(path)
        except OSError:
            pass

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



# --------------------------------------------------------------------------- the one-shot helper

RELAY_GROUP = "cockpit-guac-rdp"
HELPER_ACTIONS = ("enable", "disable")
_INSTANCE_RE = re.compile(r"^[0-9]{1,10}\Z")
_ERR_RE = re.compile(r"^[a-z0-9-]{1,40}\Z")
_STEP_KEYS = ("account", "password", "accountsservice", "ssh", "shared", "link", "home_link")


def result_path(cfg, uid):
    return os.path.join(cfg.secret_dir, "companion-%d.json" % uid)


def sanitize_result(r):
    """What the broker hands to the page: fixed keys, fixed types, step words only. NEVER anything else (and the
    helper never has a password to put here: it is generated, piped to chpasswd and dropped)."""
    if not isinstance(r, dict):
        return {"ok": False, "error": "helper-failed"}
    out = {"ok": bool(r.get("ok"))}
    e = r.get("error")
    if not out["ok"]:
        out["error"] = e if isinstance(e, str) and _ERR_RE.match(e) else "helper-failed"
    for k in ("name", "group", "shared_dir"):
        if isinstance(r.get(k), str) and len(r[k]) <= 256:
            out[k] = r[k]
    if isinstance(r.get("uid"), int) and not isinstance(r.get("uid"), bool):
        out["uid"] = r["uid"]
    for k in ("exists", "mapped", "disabled", "collision", "created", "already"):
        if isinstance(r.get(k), bool):
            out[k] = r[k]
    st = r.get("steps")
    if isinstance(st, dict):
        out["steps"] = {k: str(v)[:160] for k, v in st.items() if k in _STEP_KEYS and isinstance(v, str)}
    return out


def read_result(path, owner_uid):
    """The helper's result file: a regular file owned by root, not group/other accessible, never a symlink."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077 or st.st_uid != owner_uid:
            return None
        return json.loads(os.read(fd, 1 << 16).decode("utf-8", "replace"))
    except ValueError:
        return None
    finally:
        os.close(fd)


def run_helper(action, instance, cfg, member_check, companions=None):
    """The whole of what edy-rdp-selkies-companion does. `instance` is the systemd instance string and is trusted for
    NOTHING but being a decimal uid: everything else is decided here from the passwd database and the mapping.
    Returns the process exit code (0 = a result file was written, whatever it says; 2 = bad invocation)."""
    if action not in HELPER_ACTIONS or not isinstance(instance, str) or not _INSTANCE_RE.match(instance):
        log.error("bad invocation")
        return 2
    uid = int(instance)
    comps = companions or Companions(cfg)
    if not cfg.uid_ok(uid):                                    # a real login account: not root, not a system uid, not the relay
        res = {"ok": False, "error": "denied"}
    elif not member_check(uid, RELAY_GROUP):
        res = {"ok": False, "error": "denied"}
    elif comps.owner_of(uid) is not None:                      # a companion can never have a companion
        res = {"ok": False, "error": "denied"}
    else:
        res = comps.enable(uid) if action == "enable" else comps.disable(uid)
        if res.get("ok") and action == "disable":
            res = dict(res, **comps.status(uid))
    try:
        _atomic_write(result_path(cfg, uid), json.dumps(sanitize_result(res)), 0o600)
    except OSError as e:
        log.error("cannot write the result: %s", e)
        return 1
    log.info("companion %s uid=%d result=%s", action, uid, "ok" if res.get("ok") else res.get("error"))
    return 0
