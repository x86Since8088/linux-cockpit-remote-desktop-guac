# SPDX-License-Identifier: BSD-3-Clause
#
# edy_rdp_shim_run -- the shim engine's DOING half (docs/SHIMS.md). Two runners with a hard line between them:
#   * the USER runner (run_env_stage / run_display_stage / run_launch_stage / run_reap_stage / run_wrapper) runs as the run-as
#     user inside the session: the start script, its background helper, the application launcher and the Selkies-only desktop
#     entries call it. It only ever runs steps whose class is "user";
#   * the ROOT runner (apply_root / cleanup_root) runs ONLY in the one-shot unit edy-rdp-selkies-shim@<tag>.service. It only ever
#     runs steps whose class is "root".
# A step's class is decided by edy_rdp_shims.step_class(), never by the file that carries it, and each runner REFUSES the other's
# steps (tests/shims_test.py). There is no shell verb: every verb below is plain code on validated parameters.
# edy-rdp:schema shim
import errno
import fcntl
import json
import logging
import os
import pwd
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

import edy_rdp_shims as S
import edy_rdp_vdf as V

log = logging.getLogger("edy-rdp-selkies-shim")

ACT_VARS = ("DISPLAY", "XAUTHORITY", "XDG_SESSION_TYPE", "GDK_BACKEND", "QT_QPA_PLATFORM")
SECRET_DIR_DEFAULT = "/run/edy-rdp-selkies-secret"
MAX_SYNC_BYTES = 4 << 30
MAX_SYNC_FILES = 200000
TAG_RE = re.compile(r"^([0-9]{1,10})(?:-app-([a-z0-9][a-z0-9-]{0,47}))?\Z")


def audit(event, shim, ctx, **kw):
    """One line per apply/cleanup, always: shim id, app, session and uid (design 10.3 `audit`)."""
    log.info("audit %s shim=%s app=%s session=%s uid=%s run_uid=%s%s", event, shim, ctx.app_id or "-", ctx.session, ctx.owner_uid,
             ctx.run_uid, "".join(" %s=%s" % (k, v) for k, v in kw.items()))


# -- the user-level context: who this process is, and which shims apply -------------------------------------------------------
def admin_dir():
    return os.environ.get("EDY_RDP_SHIMS_ADMIN_DIR") or S.ADMIN_DIR       # the override exists for the unit tests


def admin_owner():
    return os.getuid() if os.environ.get("EDY_RDP_SHIMS_ADMIN_DIR") else 0


def load_all():
    sch = S.ShimSchemas()
    return sch, S.load_shims(sch, os.environ.get("EDY_RDP_SHIMS_SHIPPED_DIR") or None, admin_dir(), admin_owner())


def mapping():
    import edy_rdp_companion as C
    f = os.environ.get("EDY_RDP_COMPANIONS_FILE")
    return C.read_mapping(f or C.COMPANION_FILE, os.getuid() if f else 0, strict=not f)      # the override is the unit tests'


def user_context(session, app_id, profile=None):
    """(ctx, entries, loaded) for THIS process as the run-as user: the owner comes from the companion mapping. For an application
    session the stored profile (validated again) gives the command to match and the per-app shim toggles."""
    import edy_rdp_apps as A
    uid = os.getuid()
    owner, runs = uid, "login"
    for o, (c, _n) in mapping().items():
        if c == uid:
            owner, runs = o, "companion"
    root = os.environ.get("EDY_RDP_SELKIES_RUNTIME_ROOT", "/run/user")
    toggles = {}
    if session == "app" and profile is None:
        path = os.environ.get("EDY_RDP_SELKIES_APP_FILE") or os.path.join(os.environ.get("EDY_RDP_SELKIES_SECRET_DIR", SECRET_DIR_DEFAULT),
                                                                         "%d-app-%s.json" % (uid, app_id))
        try:
            profile = A.load_profile_file(path, A.Schemas(), app_id)
        except (OSError, ValueError) as e:
            log.warning("no application profile (%s): application-specific shims do not apply", e)
    if profile is not None:
        toggles = profile.get("shims") or {}
    ctx = S.Ctx.build(owner, uid, session, app_id, profile, pwd.getpwuid, root, lenient_owner=True)
    if os.environ.get("XDG_RUNTIME_DIR"):
        ctx.runtime_dir = os.environ["XDG_RUNTIME_DIR"]
    if app_id and not ctx.app:
        ctx.app = {"profile_id": app_id}
    sch, loaded = load_all()
    entries = S.select(loaded.shims, ctx, toggles, S.Probe(), with_lock=False)
    return ctx, entries, loaded


def _step_session_ok(step, session):
    w = (step.get("when") or {}).get("session")
    return w is None or w == session


def _active(entries):
    return [e for e in entries if e["state"] == "on"]


def _steps(entry, klass, stage, which="steps", session=None):
    out = []
    for st in entry["shim"].get(which) or []:
        v = S.step_verb(st)
        if S.step_class(v, st[v]) != klass:
            continue
        if stage and S.STAGE_OF.get(v) != stage:
            continue
        if session and not _step_session_ok(st, session):
            continue
        out.append((v, st[v]))
    return out


def user_path(tmpl, ctx, verb, field):
    """Expanded path of a step field, checked against the field's allowed roots: (root_path, rel_parts, full_path)."""
    name, root, parts = S.resolve_path(tmpl, ctx, S.PATH_ROOTS[(verb, field)])
    return root, parts, os.path.join(root, *parts) if parts else root


# ===================================================================================================================
# USER RUNNER
# ===================================================================================================================
def _open_parent(root, parts, create=False):
    """(dirfd, leaf): an O_PATH descriptor of the folder holding the last component, no component a symlink."""
    import edy_rdp_mounts as M
    if not parts:
        raise S.ShimError("path is the root itself")
    return M.open_dir_nofollow(root, parts[:-1], create=create), parts[-1]


def _atomic_write(root, parts, data, mode=0o600, create_parents=True):
    """Write a regular file at root/parts through a temp name in the same folder; never follows a link."""
    dfd, leaf = _open_parent(root, parts, create=create_parents)
    try:
        # O_PATH descriptors cannot be used for openat creation on every kernel: go through the /proc fd path of the folder
        base = "/proc/self/fd/%d" % dfd
        tmp = ".%s.new.%d" % (leaf, os.getpid())
        fd = os.open(os.path.join(base, tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_EXCL | os.O_CLOEXEC, mode)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            os.chmod(os.path.join(base, tmp), mode)
            os.replace(os.path.join(base, tmp), os.path.join(base, leaf))
        except BaseException:
            try:
                os.unlink(os.path.join(base, tmp))
            except OSError:
                pass
            raise
    finally:
        os.close(dfd)


def verb_profile_dir_user(params, ctx):
    root, parts, full = user_path(params["path"], ctx, "profile_dir", "path")
    if params["kind"] == "dir":
        import edy_rdp_mounts as M
        os.close(M.open_dir_nofollow(root, parts, create=True, mode=int(params.get("mode", "0700"), 8) & 0o777))
        return
    # empty_file: a regular empty file where a connect() fails (a stale object of any kind is replaced)
    dfd, leaf = _open_parent(root, parts, create=True)
    try:
        base = "/proc/self/fd/%d" % dfd
        target = os.path.join(base, leaf)
        try:
            st = os.lstat(target)
            if stat.S_ISDIR(st.st_mode):
                shutil.rmtree(target)
            else:
                os.unlink(target)
        except FileNotFoundError:
            pass
        os.close(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644))
    finally:
        os.close(dfd)


def verb_link(params, ctx):
    root, parts, full = user_path(params["path"], ctx, "link", "path")
    _, _, target = user_path(params["target"], ctx, "link", "target")
    dfd, leaf = _open_parent(root, parts, create=True)
    try:
        p = os.path.join("/proc/self/fd/%d" % dfd, leaf)
        try:
            if os.path.islink(p) and os.readlink(p) == target:
                return
            if os.path.lexists(p):
                raise S.ShimError("%s exists and is not the link" % full)
        except FileNotFoundError:
            pass
        os.symlink(target, p)
    finally:
        os.close(dfd)


def verb_copy_user(params, ctx):
    """Seed once: never overwrites. Both ends inside their roots; a source that is not a regular file is refused."""
    sroot, sparts, _ = user_path(params["from"], ctx, "copy", "from")
    droot, dparts, dfull = user_path(params["to"], ctx, "copy", "to")
    sd, sleaf = _open_parent(sroot, sparts)
    try:
        fd = os.open(os.path.join("/proc/self/fd/%d" % sd, sleaf), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    finally:
        os.close(sd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise S.ShimError("copy source is not a regular file")
        data = os.read(fd, 1 << 20)
    finally:
        os.close(fd)
    dd, dleaf = _open_parent(droot, dparts, create=True)
    try:
        if os.path.lexists(os.path.join("/proc/self/fd/%d" % dd, dleaf)):
            return
    finally:
        os.close(dd)
    _atomic_write(droot, dparts, data, int(params.get("mode", "0600"), 8) & 0o777)


def render_desktop_entry(params, libexec, shim_id):
    """The text of one same-id .desktop override."""
    def exec_line(spec, via):
        if via is not None:
            return "%s/edy-rdp-selkies-shim wrap %s %s" % (libexec, shim_id, via)
        return spec

    lines = ["[Desktop Entry]", "Type=Application"]
    ex = params["exec"]
    for k, v in params["entry"].items():
        if k in ("Type", "Exec", "Actions"):
            continue
        lines.append("%s=%s" % (k, v.replace("\n", " ")))
    lines.append("Exec=" + exec_line(ex.get("command"), ex.get("via_wrapper")))
    acts = params.get("actions") or {}
    if acts:
        lines.append("Actions=" + "".join(a + ";" for a in acts))
        for a, spec in acts.items():
            lines += ["", "[Desktop Action %s]" % a, "Exec=" + exec_line(None, spec["via_wrapper"]), "Name=" + spec["name"].replace("\n", " ")]
    return "\n".join(lines) + "\n"


def pin_launcher(ident, config_home=None):
    """The `panel_launcher` verb: `launchers = id,id` in ~/.config/selkies-desktop/config. The user's own launchers are kept: the
    id is appended to an existing value, added as a new line if there is none, left alone if already there; a value that is not a
    plain id list is replaced by just this launcher. Best effort, never fatal (a failure is logged)."""
    d = os.path.join(config_home or os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.environ.get("HOME") or "/nonexistent", ".config"),
                     "selkies-desktop")
    f = os.path.join(d, "config")
    try:
        os.makedirs(d, exist_ok=True)
        if os.path.islink(f):
            return False
        old = ""
        if os.path.isfile(f):
            with open(f, encoding="utf-8", errors="replace") as fh:
                old = fh.read()
        lines = old.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        out, found = [], False
        for line in lines:
            m = re.match(r"^[ \t\r\n\f\v]*launchers[ \t\r\n\f\v]*=(.*)$", line)
            if m:
                found = True
                val = m.group(1).strip(" \t\r\n\f\v")
                new = ident
                if re.match(r"^[A-Za-z0-9._@+,\s-]*$", val):
                    have = any((t[:-8] if t.endswith(".desktop") else t) == ident for t in val.replace(",", " ").split())
                    if have:
                        new = val
                    elif val.replace(",", "").replace(" ", ""):
                        new = val.rstrip(" \t\r\n\f\v,") + "," + ident
                line = "launchers = " + new
            out.append(line)
        if not found:
            out.append("launchers = " + ident)
        tmp = os.path.join(d, ".config.new.%d" % os.getpid())
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write("".join(x + "\n" for x in out))
        os.chmod(tmp, 0o644)
        os.replace(tmp, f)
        return True
    except OSError as e:
        log.warning("could not pin the launcher %s: %s", ident, e)
        return False


def run_env_stage(entries, ctx, env, libexec, config_home=None):
    """Apply the user steps of the `env` stage in order. Returns the records the start script exports: [("set", NAME, value),
    ("unset", NAME)]. `env` is the environment as the script has it (appends read it; the dict is updated)."""
    records = []
    env = dict(env)
    overrides = []

    def setv(k, v):
        env[k] = v
        records.append(("set", k, v))
    for e in _active(entries):
        sid = e["id"]
        for verb, p in _steps(e, "user", "env", session=ctx.session):
            try:
                if verb == "env":
                    for k, v in (p.get("set") or {}).items():
                        setv(k, S.expand(v, ctx))
                    for k, spec in (p.get("append") or {}).items():
                        cur = env.get(k, "")
                        setv(k, (cur + spec["sep"] if cur else "") + S.expand(spec["value"], ctx))
                    for k in p.get("unset") or []:
                        env.pop(k, None)
                        records.append(("unset", k))
                elif verb == "profile_dir":
                    verb_profile_dir_user(p, ctx)
                elif verb == "link":
                    verb_link(p, ctx)
                elif verb == "copy":
                    verb_copy_user(p, ctx)
                elif verb == "desktop_override":
                    overrides.append((sid, p))
                elif verb == "panel_launcher":
                    pin_launcher(p["id"], config_home)
                elif verb == "sync":
                    sync_paths(p, ctx, None)
                else:
                    raise S.ShimError("verb %s is not a user env-stage verb" % verb)
                audit("apply", sid, ctx, verb=verb)
            except (S.ShimError, OSError) as ex:
                log.warning("shim %s: %s failed (continuing): %s", sid, verb, ex)
    if overrides:
        d = os.path.join(ctx.runtime_dir, "edy-rdp-selkies-overrides" + ("-app-" + ctx.app_id if ctx.session == "app" else ""))
        shutil.rmtree(d, ignore_errors=True)
        apps = os.path.join(d, "applications")
        os.makedirs(apps, mode=0o700, exist_ok=True)
        for sid, p in overrides:
            fn = p["id"]
            with open(os.path.join(apps, fn), "w", encoding="utf-8") as fh:
                fh.write(render_desktop_entry(p, libexec, sid))
        cur = env.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
        setv("XDG_DATA_DIRS", d + ":" + cur)
    return records


def format_records(records):
    """NUL-separated `NAME=value` (set) and `-NAME` (unset) for the start script's read loop."""
    out = []
    for r in records:
        out.append(("%s=%s" % (r[1], r[2]) if r[0] == "set" else "-" + r[1]).encode("utf-8") + b"\0")
    return b"".join(out)


# -- display stage: the port of the start script's x11 helper ----------------------------------------------------------------
def proc_environ(d):
    """Environment lines of /proc/<pid> if it is ours and readable; silent and None when not."""
    try:
        if os.stat(d).st_uid != os.getuid():
            return None
        with open(os.path.join(d, "environ"), "rb") as fh:
            return fh.read().decode("utf-8", "replace").split("\0")
    except OSError:
        return None


def find_display(proc_root, invocation):
    """DISPLAY of a process of THIS unit run (they carry EDY_RDP_SELKIES_INVOCATION=<invocation id>)."""
    if not invocation:
        return None
    want = "EDY_RDP_SELKIES_INVOCATION=" + invocation
    try:
        names = sorted(os.listdir(proc_root))
    except OSError:
        return None
    for n in names:
        if not n.isdigit():
            continue
        envs = proc_environ(os.path.join(proc_root, n))
        if envs is None or want not in envs:
            continue
        for l in envs:
            if l.startswith("DISPLAY=:"):
                return l[len("DISPLAY="):]
    return None


def _run_quiet(argv, env=None, timeout=5):
    try:
        return subprocess.run(argv, env=env, timeout=timeout, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def activation_apply(display, xauthority):
    """What D-Bus/systemd-activated services of THIS user manager get. Each command is bounded: after 5 s a warning and on."""
    env = dict(os.environ, DISPLAY=display, XAUTHORITY=xauthority, XDG_SESSION_TYPE="x11", GDK_BACKEND="x11", QT_QPA_PLATFORM="xcb")
    if not _run_quiet(["systemctl", "--user", "import-environment", *ACT_VARS], env):
        print("edy-rdp-selkies-start: systemctl --user import-environment failed or timed out (continuing)", file=sys.stderr)
    if not _run_quiet(["dbus-update-activation-environment", "--systemd", *ACT_VARS], env):
        print("edy-rdp-selkies-start: dbus-update-activation-environment failed or timed out (continuing)", file=sys.stderr)


def portal_recover():
    """COMPANION user manager only: a portal stuck from an earlier attempt (it started with no DISPLAY) is reset and stopped, so
    the NEXT call re-activates it with the environment imported right after."""
    stuck = False
    for u in ("xdg-desktop-portal-gtk.service", "xdg-desktop-portal.service"):
        try:
            r = subprocess.run(["systemctl", "--user", "show", "-p", "ActiveState", "--value", u], timeout=5, stdin=subprocess.DEVNULL,
                               capture_output=True, text=True)
            st = r.stdout.strip() if r.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            st = ""
        if st in ("failed", "activating"):
            stuck = True
    if not stuck:
        return
    _run_quiet(["systemctl", "--user", "reset-failed", "xdg-desktop-portal-gtk.service", "xdg-desktop-portal.service"], None, 5)
    if not _run_quiet(["systemctl", "--user", "stop", "xdg-desktop-portal.service", "xdg-desktop-portal-gtk.service"], None, 10):
        print("edy-rdp-selkies-start: could not stop a stuck xdg-desktop-portal (continuing)", file=sys.stderr)


def x11_record_path(ctx):
    return os.path.join(ctx.runtime_dir, "edy-rdp-selkies-x11" + ("-app-" + ctx.app_id if ctx.session == "app" else ""))


def x11_record(ctx, display, xauthority):
    p = x11_record_path(ctx)
    try:
        old = os.umask(0o077)
        try:
            with open(p, "w") as fh:
                fh.write("DISPLAY=%s\nXAUTHORITY=%s\n" % (display, xauthority))
        finally:
            os.umask(old)
    except OSError:
        pass


def activate(entries, ctx, display, xauthority):
    """The `activation_env` verb: record, then (unless a running desktop already holds the activation environment and this is an
    application) recover a stuck portal and import the display. Returns True when the import ran."""
    steps = [p for e in _active(entries) for v, p in _steps(e, "user", "display", session=ctx.session) if v == "activation_env"]
    if not steps:
        return False
    x11_record(ctx, display, xauthority)
    if ctx.session == "app" and os.path.isfile(os.path.join(ctx.runtime_dir, "edy-rdp-selkies-x11")):
        return False                                    # the desktop wins
    if any(p.get("recover_portals") for p in steps):
        portal_recover()
    activation_apply(display, xauthority)
    for e in _active(entries):
        if any(v == "activation_env" for v, _ in _steps(e, "user", "display", session=ctx.session)):
            audit("apply", e["id"], ctx, verb="activation_env")
    return True


def _copy_cookie(src, dst):
    """dst = a 0600 copy of the cookie (temp name, then rename): never a link followed, the original untouched."""
    tmp = dst + ".new"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        with os.fdopen(fd, "wb") as out, open(src, "rb") as f:
            out.write(f.read())
        os.chmod(tmp, 0o600)
        os.replace(tmp, dst)
        return True
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


# ------------------------------------------------------------------------------------------------------------------------
# upstream-patch: selkies/0023
# THE PER-SESSION X COOKIE FILE. Selkies starts every Xvfb with `-auth $XDG_RUNTIME_DIR/Xauthority` (hardcoded in --host mode): ONE file
# shared by the desktop and every application session of the uid, rewritten by each new session, with a single FamilyWild entry that
# python-xlib does not match (it wants FamilyLocal + hostname + display number). So each session derives its OWN file from that one as
# soon as its display is up: <runtime>/edy-rdp-selkies/<tag>.xauth (0700 folder, 0600 file, the run-as user's), holding the session's
# cookie as FamilyLocal(hostname, display number) -- python-xlib and libXau -- and as FamilyWild (libXau, xauth). The session's own
# programs, the polite close and the snap-readable copy use it; it is removed when the session ends.
# ------------------------------------------------------------------------------------------------------------------------
XA_LOCAL, XA_WILD = 256, 65535
XA_NAME = b"MIT-MAGIC-COOKIE-1"
XA_DIR = "edy-rdp-selkies"


def xauth_read(path, limit=65536):
    """[(family, address, number, name, data)] of an Xauthority file (nothing for a missing, unreadable or broken one)."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read(limit)
    except OSError:
        return []
    out, n = [], 0
    try:
        while n + 2 <= len(raw):
            fields = []
            fam = int.from_bytes(raw[n:n + 2], "big")
            n += 2
            for _ in range(4):
                ln = int.from_bytes(raw[n:n + 2], "big")
                v = raw[n + 2:n + 2 + ln]
                if len(v) != ln:
                    return out
                fields.append(v)
                n += 2 + ln
            out.append((fam, fields[0], fields[1], fields[2], fields[3]))
    except (IndexError, ValueError):
        pass
    return out


def xauth_pack(entries):
    def f(b):
        return len(b).to_bytes(2, "big") + b
    return b"".join(fam.to_bytes(2, "big") + f(a) + f(num) + f(name) + f(data) for fam, a, num, name, data in entries)


def display_number(display):
    m = re.match(r"^[A-Za-z0-9_.:-]*:(\d{1,5})(?:\.\d+)?$", display or "")
    return m.group(1) if m else None


def session_cookie_path(ctx):
    tag = "app-" + ctx.app_id if ctx.session == "app" else "desktop"
    return os.path.join(ctx.runtime_dir, XA_DIR, tag + ".xauth")


def write_session_cookie(src, dst, display, hostname=None):
    """dst = the session's own cookie file, from the shared file `src`: the entry of this display number when there is one, else the
    wild/first MIT-MAGIC-COOKIE-1 entry. False when there is no cookie to derive from (the caller then keeps `src`)."""
    num = display_number(display)
    if num is None:
        return False
    ents = [e for e in xauth_read(src) if e[3] == XA_NAME]
    pick = [e for e in ents if e[2] == num.encode()] or ents
    if not pick:
        return False
    data = pick[-1][4]
    host = (hostname or os.uname().nodename).encode()
    folder = os.path.dirname(dst)
    try:
        try:
            os.mkdir(folder, 0o700)
        except FileExistsError:
            pass
        st = os.lstat(folder)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            return False
        os.chmod(folder, 0o700)
    except OSError:
        return False
    tmp = dst + ".new"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        with os.fdopen(fd, "wb") as out:
            out.write(xauth_pack([(XA_LOCAL, host, num.encode(), XA_NAME, data), (XA_WILD, b"", b"", XA_NAME, data)]))
        os.chmod(tmp, 0o600)
        os.replace(tmp, dst)
        return True
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


def remove_session_cookie(ctx):
    p = session_cookie_path(ctx)
    for f in (p, p + ".new"):
        try:
            os.unlink(f)
        except OSError:
            pass
    try:
        os.rmdir(os.path.dirname(p))                     # the last session's file: the folder goes too (a busy one stays)
    except OSError:
        pass


def run_display_stage(entries, ctx, display, cookie, user):
    """The background helper of the `run` phase, once Xvfb is up: the snap-readable cookie copy, the companion's activation
    environment (desktop sessions; an application's is done synchronously by its launcher), the xhost grant."""
    copy_to, xhost = None, False
    own = session_cookie_path(ctx)
    if ctx.session == "app" and os.path.isfile(own):
        cookie = own                                      # the launcher already made it (before the program started)
    elif write_session_cookie(cookie, own, display):
        cookie = own
    for e in _active(entries):
        for v, p in _steps(e, "user", "display", session=ctx.session):
            if v == "xauth":
                dst = user_path(p["copy_to"], ctx, "xauth", "copy_to")[2]
                if os.path.isfile(cookie) and os.access(cookie, os.R_OK):
                    _copy_cookie(cookie, dst)
                copy_to = copy_to or dst
                xhost = xhost or bool(p.get("xhost"))
                audit("apply", e["id"], ctx, verb="xauth")
    xauthority = copy_to or cookie
    if ctx.session == "desktop":
        activate(entries, ctx, display, xauthority)
    else:
        x11_record(ctx, display, xauthority)
    if xhost and user and shutil.which("xhost"):
        env = dict(os.environ, DISPLAY=display, XAUTHORITY=cookie)
        if not _run_quiet(["xhost", "+SI:localuser:" + user], env, 10):
            print("edy-rdp-selkies: xhost grant failed (snap apps may not reach the display)", file=sys.stderr)


def run_reap_stage(entries, ctx, systemctl_env=None):
    """ExecStopPost, as the user: remove the cookie copy and the record; hand the activation environment on (or clear it)."""
    rec = x11_record_path(ctx)
    remove_session_cookie(ctx)
    disp = None
    try:
        with open(rec) as fh:
            for l in fh:
                if l.startswith("DISPLAY="):
                    disp = l.rstrip("\n")[8:]
                    break
    except OSError:
        pass
    for e in _active(entries):
        for v, p in _steps(e, "user", None, "cleanup", session=ctx.session):
            if v == "remove":
                try:
                    _, _, full = user_path(p["path"], ctx, "remove", "path")
                    for f in (full, full + ".new"):
                        try:
                            os.unlink(f)
                        except FileNotFoundError:
                            pass
                    audit("cleanup", e["id"], ctx, verb="remove")
                except (S.ShimError, OSError) as ex:
                    log.warning("shim %s: remove failed: %s", e["id"], ex)
            elif v == "sync":
                try:
                    sync_paths(p, ctx, None)
                except (S.ShimError, OSError) as ex:
                    log.warning("shim %s: sync failed: %s", e["id"], ex)
    try:
        os.unlink(rec)
    except OSError:
        pass
    if not any(v == "activation_env" for e in _active(entries) for v, _ in _steps(e, "user", "display", session=ctx.session)):
        return
    try:
        cur = ""
        r = subprocess.run(["systemctl", "--user", "show-environment"], timeout=5, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        for l in r.stdout.splitlines():
            if l.startswith("DISPLAY="):
                cur = l[8:]
                break
    except (OSError, subprocess.SubprocessError):
        cur = ""
    if not disp or cur != disp:
        return                                           # the activation environment is another session's: leave it
    nxt = os.path.join(ctx.runtime_dir, "edy-rdp-selkies-x11")
    if not os.path.isfile(nxt):
        import glob
        cands = sorted(glob.glob(os.path.join(ctx.runtime_dir, "edy-rdp-selkies-x11-app-*")), key=os.path.getmtime, reverse=True)
        nxt = cands[0] if cands else None
    if nxt and os.path.isfile(nxt):
        d = x = ""
        with open(nxt) as fh:
            for l in fh:
                if l.startswith("DISPLAY=") and not d:
                    d = l.rstrip("\n")[8:]
                elif l.startswith("XAUTHORITY=") and not x:
                    x = l.rstrip("\n")[11:]
        activation_apply(d, x)
    else:
        _run_quiet(["systemctl", "--user", "unset-environment", *ACT_VARS], None, 5)
        _run_quiet(["dbus-update-activation-environment", "DISPLAY=", "XAUTHORITY="], None, 5)


class LaunchPlan:
    """What the application launcher does, from the shims: the wrapper (argv), the private cookie copy and its cleanup."""

    def __init__(self):
        self.wrapper_id = None
        self.cleanups = []
        self.lifecycle = S.lifecycle_of([])           # end_when / on_end / grace / launch args+env of the matching shims

    def argv(self, argv, libexec):
        argv = list(argv) + list(self.lifecycle["launch"]["args_append"])
        if self.wrapper_id:
            path = os.path.join(libexec, "edy-rdp-selkies-shim")
            if os.access(path, os.X_OK):
                return [path, "wrap", self.wrapper_id] + list(argv[1:])
        return argv

    def cleanup(self):
        for fn in self.cleanups:
            try:
                fn()
            except OSError:
                pass


def run_launch_stage(entries, ctx, env):
    """The application launcher's part: which wrapper runs the program, and the private cookie copy (XAUTHORITY of the program and
    the window manager pointed at it). `env` is updated."""
    plan = LaunchPlan()
    plan.lifecycle = S.lifecycle_of(entries)
    for k, v in plan.lifecycle["launch"]["env"].items():
        env[k] = v
    src0 = env.get("XAUTHORITY")
    if src0 and env.get("XDG_RUNTIME_DIR") and write_session_cookie(src0, session_cookie_path(ctx), env.get("DISPLAY")):
        env["XAUTHORITY"] = session_cookie_path(ctx)      # this session's own cookie file, not the one shared by every session
        plan.cleanups.append(lambda: remove_session_cookie(ctx))
    for e in _active(entries):
        for v, p in _steps(e, "user", None, session=ctx.session):
            if v == "wrapper":
                plan.wrapper_id = e["id"]
            elif v == "xauth" and p.get("export"):
                src, rt = env.get("XAUTHORITY"), env.get("XDG_RUNTIME_DIR")
                if not src or not rt or not os.path.isfile(src):
                    continue
                try:
                    dst = user_path(p["copy_to"], ctx, "xauth", "copy_to")[2]
                except S.ShimError as ex:
                    log.warning("shim %s: %s", e["id"], ex)
                    continue
                if _copy_cookie(src, dst):
                    env["XAUTHORITY"] = dst
                    plan.cleanups.append(lambda d=dst: os.unlink(d))
    return plan


def run_wrapper(shim, ctx, args, env=None, execv=os.execv):
    """`edy-rdp-selkies-shim wrap <id> args...`: find the program, give a snap its own cookie copy, make its own profile once, and
    exec it with the prepended arguments. (The behaviour of the former edy-rdp-selkies-firefox script.)"""
    env = os.environ if env is None else env
    p = None
    for v, params in S.steps_of(shim):
        if v == "wrapper":
            p = params
    if p is None:
        raise S.ShimError("shim %s has no wrapper step" % shim["id"])
    ov = p.get("overrides") or {}
    if ov.get("home") and env.get(ov["home"]):
        ctx.run_home = env[ov["home"]]
    name = (ov.get("profile") and env.get(ov["profile"])) or (p.get("ensure_profile") or {}).get("name")
    bin_ = env.get(ov["bin"]) if ov.get("bin") and env.get(ov["bin"]) else None
    if not bin_:
        for c in p["exec"]:
            if c.startswith("/"):
                if os.access(c, os.X_OK) and os.path.isfile(c):
                    bin_ = c
                    break
            else:
                w = S.Probe(path=env.get("PATH", "")).which(c)
                if w:
                    bin_ = w
                    break
    if not bin_:
        print("edy-rdp-selkies-shim wrap: %s not found" % p["exec"][-1], file=sys.stderr)
        return 127
    is_snap = bin_.startswith("/snap/")
    xa = env.get("XAUTHORITY")
    if is_snap and p.get("xauth_snap") and xa and os.access(xa, os.R_OK):
        dst = S.expand(p["xauth_snap"], ctx)
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            old = os.umask(0o077)
            try:
                shutil.copyfile(xa, dst)
            finally:
                os.umask(old)
            env["XAUTHORITY"] = dst
        except OSError:
            pass
    ep = p.get("ensure_profile")
    if ep:
        ini = S.expand(ep["ini_snap"] if is_snap else ep["ini"], ctx)
        have = False
        try:
            with open(ini, encoding="utf-8", errors="replace") as fh:
                have = ("Name=%s" % name) in fh.read().split("\n")
        except OSError:
            pass
        if not have:
            create = [bin_] + [name if a == ep["name"] else a for a in ep["create_args"]]
            try:
                ok = subprocess.run(create, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=dict(env)).returncode == 0
            except OSError:
                ok = False
            if not ok:
                print("edy-rdp-selkies-shim wrap: could not create profile %s" % name, file=sys.stderr)
    pre = [name if a == (ep or {}).get("name") else a for a in p.get("argv_prepend") or []]
    execv(bin_, [bin_] + pre + list(args))
    return 0


# -- sync (shared by the user runner and the root runner) ----------------------------------------------------------------
def _copy_file_nofollow(sdir_fd, name, ddir_fd, mode, uid, gid, mtime):
    sfd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=sdir_fd)
    try:
        tmp = ".%s.edy-rdp-new" % name
        dfd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=ddir_fd)
        try:
            with os.fdopen(os.dup(sfd), "rb") as src, os.fdopen(dfd, "wb") as dst:
                shutil.copyfileobj(src, dst, 1 << 20)
        except BaseException:
            try:
                os.unlink(tmp, dir_fd=ddir_fd)
            except OSError:
                pass
            raise
        if uid is not None:
            os.chown(tmp, uid, gid, dir_fd=ddir_fd, follow_symlinks=False)
        os.chmod(tmp, mode & 0o777, dir_fd=ddir_fd)
        os.utime(tmp, ns=(mtime, mtime), dir_fd=ddir_fd, follow_symlinks=False)
        os.rename(tmp, name, src_dir_fd=ddir_fd, dst_dir_fd=ddir_fd)
    finally:
        os.close(sfd)


def sync_tree(sdir_fd, ddir_fd, uid, gid, budget):
    """Copy regular files and folders of the open directory sdir_fd into ddir_fd. Links, devices, sockets and fifos are skipped. Names
    are used as given by listdir (never joined into a path). `budget` = [bytes_left, files_left]."""
    for name in os.listdir(sdir_fd):
        if name in (".", "..") or "/" in name:
            continue
        try:
            st = os.stat(name, dir_fd=sdir_fd, follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISDIR(st.st_mode):
            try:
                os.mkdir(name, 0o700, dir_fd=ddir_fd)
                if uid is not None:
                    os.chown(name, uid, gid, dir_fd=ddir_fd, follow_symlinks=False)
            except FileExistsError:
                pass
            sub_s = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=sdir_fd)
            sub_d = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=ddir_fd)
            try:
                sync_tree(sub_s, sub_d, uid, gid, budget)
            finally:
                os.close(sub_s)
                os.close(sub_d)
        elif stat.S_ISREG(st.st_mode):
            budget[0] -= st.st_size
            budget[1] -= 1
            if budget[0] < 0 or budget[1] < 0:
                raise S.ShimError("sync is larger than the limit (%d bytes, %d files)" % (MAX_SYNC_BYTES, MAX_SYNC_FILES))
            _copy_file_nofollow(sdir_fd, name, ddir_fd, st.st_mode, uid, gid, st.st_mtime_ns)


def sync_paths(params, ctx, ids):
    """The `sync` verb: for each of `paths`, copy from/<p> to to/<p>. `ids` = (uid, gid) to chown the copies to, or None."""
    sroot, sparts, _ = user_path(params["from"], ctx, "sync", "from")
    droot, dparts, _ = user_path(params["to"], ctx, "sync", "to")
    budget = [MAX_SYNC_BYTES, MAX_SYNC_FILES]
    import edy_rdp_mounts as M
    uid, gid = ids if ids else (None, None)
    for rel in params["paths"]:
        comps = [c for c in rel.split("/") if c]
        M.split_parts(comps)
        try:
            sfd = M.open_dir_nofollow(sroot, sparts + comps)
        except (FileNotFoundError, NotADirectoryError, M.MountError):
            continue                                     # nothing to copy
        try:
            dfd = M.open_dir_nofollow(droot, dparts + comps, create=True, uid=uid, gid=gid, mode=0o700)
        except BaseException:
            os.close(sfd)
            raise
        try:
            # O_PATH descriptors cannot be listed: reopen as real directory descriptors through /proc/self/fd (same inode)
            s2 = os.open("/proc/self/fd/%d" % sfd, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            d2 = os.open("/proc/self/fd/%d" % dfd, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                sync_tree(s2, d2, uid, gid, budget)
            finally:
                os.close(s2)
                os.close(d2)
        finally:
            os.close(sfd)
            os.close(dfd)


# ===================================================================================================================
# ROOT RUNNER (only in edy-rdp-selkies-shim@.service)
# ===================================================================================================================
class RootState:
    """Per-tag record of what the root unit did, so cleanup undoes exactly that: /run/edy-rdp-selkies-secret/shim-state/<tag>.json."""

    def __init__(self, state_dir, tag):
        self.dir, self.tag = state_dir, tag
        self.path = os.path.join(state_dir, tag + ".json")
        self.data = {"mounts": [], "shims": [], "ctx": None}

    def save(self):
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        tmp = self.path + ".new"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(self.data, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)

    @classmethod
    def load(cls, state_dir, tag):
        st = cls(state_dir, tag)
        try:
            fd = os.open(st.path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            return None
        with os.fdopen(fd) as fh:
            st.data = json.load(fh)
        return st

    def others_mounting(self, target):
        """Other tags whose state records the same mount target."""
        out = []
        try:
            names = os.listdir(self.dir)
        except OSError:
            return out
        for n in names:
            if n.endswith(".json") and n[:-5] != self.tag:
                try:
                    with open(os.path.join(self.dir, n)) as fh:
                        d = json.load(fh)
                except (OSError, ValueError):
                    continue
                if any(m.get("target") == target for m in d.get("mounts", [])):
                    out.append(n[:-5])
        return out


def _mount_point_of(ops, fd):
    try:
        return ops.mnt_id(fd)
    except OSError:
        return None


def verb_idmap_mount(params, ctx, ops, state, bind_only=False, readonly=False):
    sroot, sparts, sfull = user_path(params["source"], ctx, "bind_ro" if bind_only else "idmap_mount", "source")
    troot, tparts, tfull = user_path(params["target"], ctx, "bind_ro" if bind_only else "idmap_mount", "target")
    if not bind_only and (ctx.owner_gid is None or ctx.run_gid is None):
        raise S.ShimError("no group ids for the mapping")
    # the target folder is created (owned by the run-as account) when missing: a snap data path may not exist before first run
    tfd = ops.open_dir(troot, tparts, create=True, uid=ctx.run_uid, gid=ctx.run_gid, mode=0o755)
    sfd = ops.open_dir(sroot, sparts)
    tree = ufd = None
    try:
        existing = [t for t in state.others_mounting(tfull)]
        if existing:                                    # another session of this account already made it: share it, the last one out unmounts
            chk = ops.open_dir(troot, tparts)
            try:
                mid = _mount_point_of(ops, chk)
            finally:
                ops.close(chk)
            state.data["mounts"].append({"target": tfull, "mnt_id": mid, "kind": "shared"})
            state.save()
            return "reused"
        tree = ops.clone_tree(sfd)
        if bind_only:
            ops.set_readonly(tree)
        else:
            ufd = ops.make_userns(ctx.owner_uid, ctx.run_uid, ctx.owner_gid, ctx.run_gid)
            ops.set_idmap(tree, ufd)
        ops.attach(tree, tfd)
        mid = _mount_point_of(ops, ops.open_dir(troot, tparts))
        state.data["mounts"].append({"target": tfull, "mnt_id": mid, "kind": "bind_ro" if bind_only else "idmap"})
        state.save()
        return "mounted"
    finally:
        for fd in (tree, ufd, sfd, tfd):
            if fd is not None:
                ops.close(fd)


def unmount_recorded(state, ctx, ops, only=None):
    """Undo the mounts this tag made, newest first. A mount another tag still uses is left; one whose mount id changed is not ours."""
    left = []
    for m in reversed(state.data.get("mounts", [])):
        tgt = m["target"]
        if only and tgt != only:
            left.append(m)
            continue
        if state.others_mounting(tgt):
            continue
        try:
            root, parts, _ = user_path(tgt, ctx, "unmount", "path")
            fd = ops.open_dir(root, parts)
        except (OSError, S.ShimError) as e:
            log.warning("unmount %s: %s", tgt, e)
            continue
        try:
            mid = _mount_point_of(ops, fd)
            if m.get("mnt_id") is not None and mid != m["mnt_id"]:
                log.warning("unmount %s: mount id %s is not the one we made (%s); leaving it", tgt, mid, m["mnt_id"])
                continue
            ops.detach(fd)
        except OSError as e:
            log.warning("unmount %s failed: %s", tgt, e)
        finally:
            ops.close(fd)
    state.data["mounts"] = [m for m in left]
    return left


def verb_profile_dir_root(params, ctx, ops):
    root, parts, full = user_path(params["path"], ctx, "profile_dir", "path")
    if params["kind"] != "dir":
        raise S.ShimError("a root profile_dir is a folder")
    gid = ctx.owner_gid if params.get("group") == "owner" else None
    mode = int(params.get("mode", "0755"), 8)
    fd = ops.open_dir(root, parts, create=True, uid=0 if gid is not None else None, gid=gid, mode=mode & 0o777)
    try:
        # owner: root; group: the owner's group; setgid + rwx for the group, as asked
        p = "/proc/self/fd/%d" % fd
        if gid is not None:
            os.chown(p, 0, gid)
        os.chmod(p, mode)
        if params.get("acl_default") == "group_rwx":
            r = subprocess.run(["setfacl", "-d", "-m", "g::rwx", p], capture_output=True, timeout=15)
            if r.returncode != 0:
                raise S.ShimError("setfacl failed: %s" % r.stderr.decode("utf-8", "replace").strip()[:120])
    finally:
        ops.close(fd)


def verb_steam_library(params, ctx):
    lib = user_path(params["library"], ctx, "steam_library", "library")[2]
    result = []
    for tmpl in params["vdf"]:
        root, parts, full = user_path(tmpl, ctx, "steam_library", "vdf")
        import edy_rdp_mounts as M
        try:
            dfd, leaf = _open_parent(root, parts)
        except (OSError, M.MountError):
            result.append((full, "no folder yet"))
            continue
        try:
            base = "/proc/self/fd/%d" % dfd
            path = os.path.join(base, leaf)
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            except FileNotFoundError:
                result.append((full, "no libraryfolders.vdf yet (Steam adds the folder in Steam > Settings > Storage)"))
                continue
            with os.fdopen(fd) as fh:
                st = os.fstat(fh.fileno())
                if not stat.S_ISREG(st.st_mode):
                    raise S.ShimError("%s is not a regular file" % full)
                text = fh.read(V.MAX_BYTES + 1)
            try:
                doc = V.parse(text)
                doc, changed = V.add_library(doc, lib)
            except V.VdfError as e:
                result.append((full, "left alone: %s" % e))
                continue
            if not changed:
                result.append((full, "already registered"))
                continue
            bak = path + ".edy-rdp-backup"
            if not os.path.lexists(bak):
                bfd = os.open(bak, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, st.st_mode & 0o777)
                with os.fdopen(bfd, "w") as fh:
                    fh.write(text)
                os.chown(bak, st.st_uid, st.st_gid, follow_symlinks=False)
            tmp = path + ".edy-rdp-new"
            nfd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_EXCL, st.st_mode & 0o777)
            with os.fdopen(nfd, "w") as fh:
                fh.write(V.dumps(doc))
            os.chown(tmp, st.st_uid, st.st_gid, follow_symlinks=False)
            os.chmod(tmp, st.st_mode & 0o7777)
            os.replace(tmp, path)
            result.append((full, "registered"))
        finally:
            os.close(dfd)
    return result


def _check_roots_account(ctx):
    if ctx.owner_uid == ctx.run_uid:
        raise S.ShimError("root steps need a Separate account (owner != run-as)")


def run_root_step(verb, params, ctx, ops, state, shim_id):
    """One root-class step. Refuses a user-class one (the runners never cross)."""
    if S.step_class(verb, params) != "root":
        raise S.ShimError("refusing: %s is not a root-class step" % verb)
    _check_roots_account(ctx)
    if verb == "idmap_mount":
        return verb_idmap_mount(params, ctx, ops, state)
    if verb == "bind_ro":
        return verb_idmap_mount(params, ctx, ops, state, bind_only=True)
    if verb == "profile_dir":
        return verb_profile_dir_root(params, ctx, ops)
    if verb == "sync":
        ids = (ctx.run_uid, ctx.run_gid) if params["chown"] == "run_as" else (ctx.owner_uid, ctx.owner_gid)
        return sync_paths(params, ctx, ids)
    if verb == "copy":
        return verb_copy_user(params, ctx)
    if verb == "steam_library":
        return verb_steam_library(params, ctx)
    raise S.ShimError("verb %s has no root implementation" % verb)


def run_user_step_refused(verb, params):
    """The user runner's guard, used by tests and by run_env_stage callers that take steps from outside."""
    if S.step_class(verb, params) == "root":
        raise S.ShimError("refusing: %s is a root-class step" % verb)


class LockFile:
    """flock on /run/.../shim-<shim>-<owner>.lock for the duration of the apply: two launches cannot both pass the lock check."""

    def __init__(self, directory, name):
        os.makedirs(directory, mode=0o700, exist_ok=True)
        self.fd = os.open(os.path.join(directory, name), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        fcntl.flock(self.fd, fcntl.LOCK_EX)

    def release(self):
        try:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
        finally:
            os.close(self.fd)


HOLD_DIR = "shim-holds"


def write_hold(secret_dir, name, ctx, tag, sid):
    """Record that shim `sid` holds lock `name` for the owner: secret_dir/shim-holds/<name>.<owner_uid>.<tag>.hold, root-only (dir 0700,
    file 0600). The broker's lock check (Probe.holds) reads it and trusts it only when owner and mode say root wrote it."""
    d = os.path.join(secret_dir, HOLD_DIR)
    os.makedirs(d, mode=0o700, exist_ok=True)
    path = os.path.join(d, "%s.%d.%s.hold" % (name, ctx.owner_uid, tag))
    tmp = path + ".new"
    try:
        os.unlink(tmp)
    except OSError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump({"v": 1, "name": name, "owner_uid": ctx.owner_uid, "run_uid": ctx.run_uid, "tag": tag, "shim": sid}, fh)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def mountinfo_has(path, mountinfo="/proc/self/mountinfo"):
    """True when `path` (or its resolved form) is a mount point in the mount table. Reads the table, not an unmount's return code. An
    unreadable table counts as mounted: the lock errs toward staying held."""
    want = {path, os.path.realpath(path)}
    try:
        with open(mountinfo, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                f = line.split()
                if len(f) > 4:
                    mp = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), f[4])
                    if mp in want:
                        return True
    except OSError:
        return True
    return False


def release_holds(secret_dir, tag):
    """Remove every hold record of this tag (the end of cleanup: the mount is gone)."""
    d = os.path.join(secret_dir, HOLD_DIR)
    try:
        names = os.listdir(d)
    except OSError:
        return
    for n in names:
        if n.endswith(".%s.hold" % tag):
            try:
                os.unlink(os.path.join(d, n))
            except OSError:
                pass


def parse_tag(tag):
    m = TAG_RE.match(tag or "") if isinstance(tag, str) else None
    if not m:
        raise S.ShimError("bad instance")
    return int(m.group(1)), m.group(2)


def read_plan(path, owner_uid=0):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077 or st.st_uid != owner_uid or st.st_size > 16384:
            raise S.ShimError("the plan file has the wrong owner, mode or size")
        doc = json.loads(os.read(fd, 16385).decode("utf-8"))
    finally:
        os.close(fd)
    return doc


def build_root_ctx(plan, run_uid_from_tag, app_from_tag, mapping, getpwuid=pwd.getpwuid, shared_root=S.SHARED_ROOT, runtime_root="/run/user"):
    """The Ctx of a root apply, from numbers only; the owner->run mapping must be in /etc/edy-rdp/companions."""
    if not isinstance(plan, dict) or plan.get("v") != 1:
        raise S.ShimError("bad plan")
    owner, run = plan.get("owner_uid"), plan.get("run_uid")
    if not (isinstance(owner, int) and isinstance(run, int)) or run != run_uid_from_tag or owner < 1 or run < 1:
        raise S.ShimError("bad plan uids")
    if owner == run or mapping.get(owner, (None,))[0] != run:
        raise S.ShimError("uid %d is not the companion of uid %d" % (run, owner))
    sess = plan.get("session")
    app_id = plan.get("app_id")
    if sess not in ("desktop", "app") or (sess == "app") != bool(app_from_tag) or (sess == "app" and app_id != app_from_tag):
        raise S.ShimError("bad plan session")
    app = plan.get("app") if isinstance(plan.get("app"), dict) else {}
    ctx = S.Ctx.build(owner, run, sess, app_id, None, getpwuid, runtime_root, shared_root)
    ctx.app = {k: (app.get(k) if isinstance(app.get(k), str) else None) for k in ("exec", "snap", "desktop_id", "profile_id")}
    return ctx


def apply_root(tag, secret_dir, shims, mapping, ops, probe=None, getpwuid=pwd.getpwuid, shared_root=S.SHARED_ROOT, lock_dir=None,
               runtime_root="/run/user", plan_owner=0):
    """The root unit's apply. Returns (rc, result dict). Never raises for a refusal: the result says why (the broker shows it)."""
    run_uid, app_tag = parse_tag(tag)
    plan = read_plan(os.path.join(secret_dir, tag + ".shims.json"), plan_owner)      # root-owned in the unit; a test passes its own uid
    ctx = build_root_ctx(plan, run_uid, app_tag, mapping, getpwuid, shared_root, runtime_root)
    ids = plan.get("ids")
    if not isinstance(ids, list) or len(ids) > 16 or not all(isinstance(i, str) and S.SHIM_ID_RE.match(i) for i in ids):
        raise S.ShimError("bad plan ids")
    if RootState.load(os.path.join(secret_dir, "shim-state"), tag) is not None:
        # a cleanup of this tag did not finish (a mount was still there): retry it before anything new is mounted; refuse while it fails
        if cleanup_root(tag, secret_dir, shims, mapping, ops, getpwuid=getpwuid, shared_root=shared_root, runtime_root=runtime_root) != 0:
            return 1, {"ok": False, "reason": "failed", "shim": "cleanup-retry",
                       "message": "the previous session's mount is still in place and could not be removed"}
    state = RootState(os.path.join(secret_dir, "shim-state"), tag)
    state.data["ctx"] = {"owner_uid": ctx.owner_uid, "run_uid": ctx.run_uid, "session": ctx.session, "app_id": ctx.app_id, "app": ctx.app}
    state.data["shims"] = list(ids)
    locks = []
    try:
        entries = S.select(shims, ctx, plan.get("toggles") or {}, probe, with_lock=False)
        by = {e["id"]: e for e in entries}
        for sid in ids:
            e = by.get(sid)
            if e is None or e["state"] != "on":
                return 3, {"ok": False, "reason": "unavailable", "shim": sid, "message": (e or {}).get("reason") or "not applicable"}
        for sid in ids:
            sh = by[sid]["shim"]
            if sh.get("lock"):
                locks.append(LockFile(lock_dir or os.path.join(secret_dir, "shim-locks"), "%s-%d.lock" % (sid, ctx.owner_uid)))
                why = S.check_lock(sh, ctx, probe or S.Probe(holds_dir=os.path.join(secret_dir, HOLD_DIR), trusted_uid=plan_owner))
                if why:
                    return 3, {"ok": False, "reason": "locked", "shim": sid, "message": why}
        state.save()
        for sid in ids:                                   # the lock is held from before the first step until cleanup has run
            hold = (by[sid]["shim"].get("lock") or {}).get("hold")
            if hold:
                write_hold(secret_dir, hold, ctx, tag, sid)
        for sid in ids:
            sh = by[sid]["shim"]
            for verb, params in S.steps_of(sh, "steps", "root", session=ctx.session):
                try:
                    out = run_root_step(verb, params, ctx, ops, state, sid)
                    audit("apply", sid, ctx, verb=verb, result=out if isinstance(out, str) else "ok")
                except (S.ShimError, OSError) as e:
                    audit("failed", sid, ctx, verb=verb, error=str(e)[:160])
                    cleanup_root(tag, secret_dir, shims, mapping, ops, getpwuid=getpwuid, shared_root=shared_root, state=state, ctx=ctx,
                                 runtime_root=runtime_root)
                    return 1, {"ok": False, "reason": "failed", "shim": sid, "message": "%s: %s" % (verb, e)}
        state.save()
        return 0, {"ok": True, "applied": list(ids)}
    finally:
        for lf in locks:
            lf.release()


def cleanup_root(tag, secret_dir, shims, mapping, ops, getpwuid=pwd.getpwuid, shared_root=S.SHARED_ROOT, state=None, ctx=None,
                 runtime_root="/run/user"):
    """Undo what apply recorded: the cleanup steps of the shims (sync back ...), then every recorded mount; then the state file."""
    parse_tag(tag)
    state = state or RootState.load(os.path.join(secret_dir, "shim-state"), tag)
    if state is None:
        release_holds(secret_dir, tag)
        return 0
    if ctx is None:
        c = state.data.get("ctx") or {}
        try:
            ctx = S.Ctx.build(c["owner_uid"], c["run_uid"], c["session"], c.get("app_id"), None, getpwuid, runtime_root, shared_root)
            ctx.app = c.get("app") or {}
        except (KeyError, S.ShimError) as e:
            log.warning("cleanup %s: cannot rebuild the context: %s", tag, e)
            return 1                                      # the hold stays: we cannot say the mount is gone
    rc = 0
    recorded = [dict(m) for m in state.data.get("mounts", [])]
    for sid in reversed(state.data.get("shims", [])):
        sh = shims.get(sid)
        if not sh:
            continue
        for verb, params in S.steps_of(sh, "cleanup", "root", session=ctx.session):
            try:
                if verb == "unmount":
                    unmount_recorded(state, ctx, ops, only=user_path(params["path"], ctx, "unmount", "path")[2])
                elif verb == "sync":
                    run_root_step("sync", params, ctx, ops, state, sid)
                audit("cleanup", sid, ctx, verb=verb)
            except (S.ShimError, OSError) as e:
                log.warning("cleanup %s %s: %s", sid, verb, e)
                rc = 1
    unmount_recorded(state, ctx, ops)                     # whatever is still recorded
    # The hold is released only when the mount table says every mount this tag made is gone (not on an unmount's return code). A mount that
    # another tag still uses is that tag's business (it has its own hold). On "still mounted": keep the hold and the state (so a retry
    # knows what to undo), say so loudly and fail, so the unit's stop result and the journal show it.
    is_mounted = getattr(ops, "is_mounted", None) or mountinfo_has
    still = [m for m in recorded if is_mounted(m["target"]) and not state.others_mounting(m["target"])]
    if still:
        for m in still:
            log.error("cleanup %s: %s is still a mount point; the Steam lock stays held until it is unmounted", tag, m["target"])
            audit("cleanup-incomplete", ",".join(state.data.get("shims", [])) or "-", ctx, path=m["target"])
        state.data["mounts"] = still
        try:
            state.save()
        except OSError as e:
            log.error("cleanup %s: cannot keep the state: %s", tag, e)
        return 1
    release_holds(secret_dir, tag)                        # only now: the mount is gone, the lock is free
    try:
        os.unlink(state.path)
    except OSError:
        pass
    return rc
