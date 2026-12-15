# SPDX-License-Identifier: BSD-3-Clause
#
# edy_rdp_shims -- the shim engine's DECIDING half (docs/SHIMS.md): load and validate the YAML shims, match them to an application
# and a run mode, check `requires` and `lock`, expand placeholders and keep every path inside its allowed roots. It runs nothing
# that changes the system; selkies/edy_rdp_shim_run.py applies the steps (user level in the session, root level in the one-shot
# unit). The root broker imports THIS file only to validate and decide, so its sandbox is unchanged.
# edy-rdp:schema shim
#
# YAML is read with yaml.safe_load ONLY (python3-yaml). A file that is not valid YAML, not a mapping, too large, not root-owned
# (admin directory) or that fails schema/shim.json is SKIPPED AND REPORTED, never partly applied.
import fnmatch
import json
import logging
import os
import pwd
import re
import stat

import edy_rdp_apps as A

log = logging.getLogger("edy-rdp-selkies-shim")

try:                                    # python3-yaml; a host without it loads no shim (reported), nothing else breaks
    import yaml
except ImportError:                     # pragma: no cover - exercised through the `yaml is None` test
    yaml = None

SHIM_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}\Z")
SHIM_FILE_MAX = 64 * 1024
ADMIN_DIR = "/etc/edy-rdp/shims.d"
SHARED_ROOT = "/mnt/edy-rdp-shared"
COMPANION_FILE = "/etc/edy-rdp/companions"
OWNER_NAME_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}\Z")
APP_ID_RE = A.APP_ID_RE
PLACEHOLDERS = ("owner_home", "run_home", "uid", "run_uid", "owner", "runtime_dir", "app_id", "display")
_PH_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")

ROOT_VERBS = ("idmap_mount", "bind_ro", "steam_library")        # always root level
ALWAYS_USER_VERBS = ("env", "xauth", "wrapper", "link", "activation_env", "desktop_override", "panel_launcher")
VERBS = ("env", "xauth", "wrapper", "profile_dir", "link", "idmap_mount", "bind_ro", "copy", "sync", "activation_env",
         "desktop_override", "panel_launcher", "steam_library")  # the twelve of the design + steam_library (design 10.4: libraryfolders.vdf)
CLEANUP_VERBS = ("unmount", "sync", "remove")
STAGE_OF = {"env": "env", "profile_dir": "env", "link": "env", "copy": "env", "desktop_override": "env", "panel_launcher": "env",
            "sync": "env", "xauth": "display", "activation_env": "display", "wrapper": "launch"}

# Environment variables a shim may never set (any source), and the session-type names only a SHIPPED shim may set.
ENV_HARD_DENY = {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR", "INVOCATION_ID",
                 "SESSION_MANAGER", "DBUS_SESSION_BUS_ADDRESS", "DBUS_SYSTEM_BUS_ADDRESS", "PULSE_SERVER", "PULSE_SOURCE",
                 "PULSE_RUNTIME_PATH", "PULSE_SINK", "BASH_ENV", "ENV", "IFS", "XDG_DATA_DIRS", "XDG_SESSION_ID", "XDG_SESSION_PATH",
                 "XDG_SESSION_CLASS", "XDG_SESSION_DESKTOP"}
ENV_HARD_PREFIXES = ("LD_", "SELKIES_", "EDY_RDP_", "PYTHON")
ENV_SESSION_TYPE = {"GDK_BACKEND", "QT_QPA_PLATFORM", "SDL_VIDEODRIVER", "MOZ_ENABLE_WAYLAND", "ELECTRON_OZONE_PLATFORM_HINT",
                    "CLUTTER_BACKEND", "DISABLE_WAYLAND", "WAYLAND_DISPLAY", "XDG_SESSION_TYPE", "XDG_CURRENT_DESKTOP", "DESKTOP_SESSION"}


class ShimError(Exception):
    """A shim step that cannot be applied (the shim is reported and, for root steps, the launch refused)."""


# -- schema ----------------------------------------------------------------------------------------------------------------
class ShimSchemas:
    """schema/shim.json, in the shape edy_rdp_apps.check() wants (`ref`)."""

    def __init__(self, schema_dir=None):
        d = schema_dir or A.default_schema_dir()
        with open(os.path.join(d, "shim.json"), encoding="utf-8") as fh:
            self.doc = json.load(fh)
        self.by_id = {self.doc["$id"]: self.doc}
        self.profile = self.doc

    def ref(self, ref):
        base, _, ptr = ref.partition("#")
        node = self.by_id[base] if base else self.doc
        for part in [p for p in ptr.split("/") if p]:
            node = node[part.replace("~1", "/").replace("~0", "~")]
        return node


def default_shipped_dir():
    return os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "shims")


# -- context, placeholders, paths --------------------------------------------------------------------------------------------
class Ctx:
    """Who runs what, where. `owner_*` is the user who asked, `run_*` the account the session runs as (the same for This login)."""

    def __init__(self, owner_uid, owner, owner_home, run_uid, run_home, runtime_dir, runs_in, session, app_id=None, app=None,
                 display=None, shared_root=SHARED_ROOT, run_user=None, owner_gid=None, run_gid=None):
        self.owner_uid, self.owner, self.owner_home = owner_uid, owner, owner_home
        self.run_uid, self.run_home, self.runtime_dir = run_uid, run_home, runtime_dir
        self.runs_in, self.session = runs_in, session
        self.app_id = app_id
        self.app = app or {}                 # {"exec": basename, "snap": name|None, "desktop_id": ..., "profile_id": id}
        self.display = display
        self.shared_root = shared_root
        self.run_user, self.owner_gid, self.run_gid = run_user, owner_gid, run_gid

    def values(self):
        return {"owner_home": self.owner_home, "run_home": self.run_home, "uid": str(self.owner_uid), "run_uid": str(self.run_uid),
                "owner": self.owner, "runtime_dir": self.runtime_dir, "app_id": self.app_id, "display": self.display}

    def roots(self):
        return {"owner_home": self.owner_home, "run_home": self.run_home, "runtime_dir": self.runtime_dir, "shared": self.shared_root}

    @classmethod
    def build(cls, owner_uid, run_uid, session, app_id=None, profile=None, getpwuid=pwd.getpwuid, runtime_root="/run/user",
              shared_root=SHARED_ROOT, display=None, lenient_owner=False):
        """From uids (never from names the caller sent). Raises ShimError when an account or its home is unusable.
        `lenient_owner`: a user-level caller that cannot resolve the OWNER (not in its account database) gets a placeholder
        name and home; nothing under it is ever touched by a user-level step."""
        try:
            r = getpwuid(run_uid)
        except KeyError as e:
            raise ShimError("no such account (%s)" % e)
        try:
            o = getpwuid(owner_uid)
        except KeyError as e:
            if not lenient_owner:
                raise ShimError("no such account (%s)" % e)
            o = pwd.struct_passwd(("owner-%d" % owner_uid, "x", owner_uid, owner_uid, "", "/nonexistent/owner-%d" % owner_uid, "/bin/false"))
        if not OWNER_NAME_RE.match(o.pw_name) or not OWNER_NAME_RE.match(r.pw_name):
            raise ShimError("unusable account name")
        for h in (o.pw_dir, r.pw_dir):
            if not h.startswith("/") or h in ("/", "") or any(c in ("", ".", "..") for c in h.split("/")[1:]) or "\0" in h:
                raise ShimError("unusable home folder")
        app = None
        if profile is not None:
            app = app_info(profile)
        return cls(owner_uid, o.pw_name, o.pw_dir.rstrip("/"), run_uid, r.pw_dir.rstrip("/"), "%s/%d" % (runtime_root, run_uid),
                   "login" if owner_uid == run_uid else "companion", session, app_id, app, display, shared_root, r.pw_name,
                   o.pw_gid, r.pw_gid)


def app_info(profile, snap_bin="/snap/bin"):
    """What a shim can match on, from a validated app profile: the base name of the command, the snap it comes from (a
    /snap/bin/<name> command, or a bare name that /snap/bin has), its id."""
    argv0 = (profile.get("command") or [""])[0]
    base = os.path.basename(argv0)
    snap = None
    if argv0.startswith(snap_bin + "/"):
        snap = base
    elif "/" not in argv0 and base and os.path.exists(os.path.join(snap_bin, base)) and not os.path.exists("/usr/bin/" + base):
        snap = base
    return {"exec": base, "snap": snap, "desktop_id": profile.get("desktop_id"), "profile_id": profile.get("id")}


def expand(template, ctx):
    """Replace {placeholders}; an unknown one, or one with no value here, is an error. Never evaluates anything."""
    vals = ctx.values()

    def sub(m):
        k = m.group(1)
        if k not in PLACEHOLDERS:
            raise ShimError("unknown placeholder {%s}" % k)
        v = vals.get(k)
        if v is None:
            raise ShimError("placeholder {%s} has no value here" % k)
        return str(v)
    out = _PH_RE.sub(sub, template)
    if "{" in out or "}" in out:
        raise ShimError("stray brace in %r" % template[:80])
    return out


def split_abs(path):
    """['a','b'] of '/a/b'; refuses '..', '.', empty components, NUL and relative paths."""
    if not isinstance(path, str) or not path.startswith("/") or "\0" in path:
        raise ShimError("not an absolute path: %r" % str(path)[:80])
    parts = path.split("/")[1:]
    if parts and parts[-1] == "":
        parts = parts[:-1]
    if any(p in ("", ".", "..") for p in parts):
        raise ShimError("path has an empty, '.' or '..' component: %r" % path[:120])
    return parts


def resolve_path(template, ctx, allowed):
    """Expand `template` and return (root_name, root_path, rel_parts). `allowed` = names from ctx.roots(). The path must be
    the root itself or inside it, textually; filesystem-level symlink refusal is open_dir_nofollow's job."""
    path = expand(template, ctx)
    parts = split_abs(path)
    roots = ctx.roots()
    for name in allowed:
        root = roots.get(name)
        if not root:
            continue
        rparts = split_abs(root)
        if parts[:len(rparts)] == rparts:
            return name, root, parts[len(rparts):]
    raise ShimError("%s is outside the allowed roots (%s)" % (path[:120], ", ".join(allowed)))


# Allowed roots per path field: (verb, field) -> names of ctx.roots()
PATH_ROOTS = {
    ("xauth", "copy_to"): ("runtime_dir", "run_home"),
    ("wrapper", "xauth_snap"): ("run_home",), ("wrapper", "ini"): ("run_home",), ("wrapper", "ini_snap"): ("run_home",),
    ("profile_dir", "path"): ("runtime_dir", "run_home", "shared"),
    ("link", "path"): ("run_home",), ("link", "target"): ("run_home", "shared"),
    ("idmap_mount", "source"): ("owner_home",), ("idmap_mount", "target"): ("run_home",),
    ("bind_ro", "source"): ("owner_home", "run_home", "shared"), ("bind_ro", "target"): ("run_home", "shared"),
    ("copy", "from"): ("owner_home", "run_home", "shared"), ("copy", "to"): ("run_home",),
    ("sync", "from"): ("owner_home", "run_home", "shared"), ("sync", "to"): ("owner_home", "run_home", "shared"),
    ("steam_library", "library"): ("shared",), ("steam_library", "vdf"): ("owner_home", "run_home"),
    ("unmount", "path"): ("run_home", "shared"), ("remove", "path"): ("runtime_dir", "run_home"),
}


def step_verb(step):
    ks = [k for k in step if k != "when"]
    return ks[0] if len(ks) == 1 else None


def step_class(verb, params):
    """'root' or 'user': which runner may run this step."""
    if verb in ROOT_VERBS:
        return "root"
    if verb == "sync":
        return "root" if params.get("chown") else "user"
    if verb == "profile_dir":
        p = params.get("path", "")
        return "root" if (params.get("group") or params.get("acl_default") or p.startswith(SHARED_ROOT + "/") or p.startswith("/mnt/")) else "user"
    if verb == "copy":
        return "root" if params.get("from", "").startswith("{owner_home}") else "user"
    if verb == "unmount":
        return "root"
    return "user"


def step_paths(verb, params):
    """[(field, template)] of every path template a step carries."""
    out = []
    for f in ("path", "target", "source", "copy_to", "xauth_snap", "from", "to", "library"):
        if isinstance(params.get(f), str) and (verb, f) in PATH_ROOTS:
            out.append((f, params[f]))
    for t in params.get("vdf") or []:
        out.append(("vdf", t))
    ep = params.get("ensure_profile")
    if isinstance(ep, dict):
        out += [("ini", ep["ini"]), ("ini_snap", ep["ini_snap"])]
    return out


def _probe_ctx():
    return Ctx(1000, "owner", "/home/owner", 1001, "/home/run", "/run/user/1001", "companion", "app", "app-id", {}, display=":1")


def _static_check_step(step, shipped, where, errs):
    verb = step_verb(step)
    params = step[verb]
    probe = _probe_ctx()
    for field, tmpl in step_paths(verb, params):
        try:
            t2 = tmpl.replace("{display}", ":1") if (verb == "xauth" and field == "copy_to") else tmpl
            resolve_path(t2, probe, PATH_ROOTS[(verb, field)])
        except ShimError as e:
            errs.append("%s.%s: %s" % (where, field, e))
    for field, v in _strings(params):
        if "{display}" in v and not (verb == "xauth" and field == "copy_to"):
            errs.append("%s: {display} is only available to xauth.copy_to" % where)
        try:
            expand(v.replace("{display}", ":1"), probe) if "{" in v and verb != "desktop_override" else None
        except ShimError as e:
            errs.append("%s: %s" % (where, e))
    if verb == "env":
        names = list((params.get("set") or {})) + list((params.get("append") or {})) + list(params.get("unset") or [])
        if not names:
            errs.append("%s: env has nothing to do" % where)
        for n in names:
            if n in ENV_HARD_DENY or n.startswith(ENV_HARD_PREFIXES):
                errs.append("%s: environment variable %s is never allowed in a shim" % (where, n))
            elif n in ENV_SESSION_TYPE and not shipped:
                errs.append("%s: %s is a session-type variable only a shipped shim may set" % (where, n))
    if verb == "desktop_override":
        ex = params.get("exec") or {}
        if bool(ex.get("via_wrapper") is not None) == bool(ex.get("command")):
            errs.append("%s: desktop_override.exec needs exactly one of via_wrapper, command" % where)


def _check_lifecycle(lc, doc, shipped):
    errs = []
    if lc.get("end_when") == "dbus-name-lost" and not lc.get("dbus_name"):
        errs.append("lifecycle.end_when dbus-name-lost needs dbus_name")
    if lc.get("dbus_name") and lc.get("end_when") != "dbus-name-lost":
        errs.append("lifecycle.dbus_name is only used by end_when: dbus-name-lost")
    if lc.get("end_when") and lc["end_when"] != "process-group-exit" and "app" not in (doc.get("match") or {}):
        errs.append("lifecycle.end_when other than process-group-exit needs match.app (it is a property of one application)")
    for n in (lc.get("launch") or {}).get("env") or {}:
        if n in ENV_HARD_DENY or n.startswith(ENV_HARD_PREFIXES):
            errs.append("lifecycle.launch.env: environment variable %s is never allowed in a shim" % n)
        elif n in ENV_SESSION_TYPE and not shipped:
            errs.append("lifecycle.launch.env: %s is a session-type variable only a shipped shim may set" % n)
    return errs


LIFECYCLE_DEFAULT = {"end_when": "process-group-exit", "on_end": "close-popout", "grace": 3, "launch": {"args_append": [], "env": {}}}


def lifecycle_of(entries):
    """The merged lifecycle of the ACTIVE entries of select() (state on), in (order, id) order; a later shim's key wins, launch args and
    env accumulate. Always a full mapping (LIFECYCLE_DEFAULT where nothing says otherwise)."""
    out = json.loads(json.dumps(LIFECYCLE_DEFAULT))
    for e in entries:
        if e.get("state") != "on" or not e.get("enabled", True):
            continue
        lc = (e.get("shim") or {}).get("lifecycle") or {}
        for k in ("end_when", "dbus_name", "on_end", "grace"):
            if k in lc:
                out[k] = lc[k]
        ln = lc.get("launch") or {}
        out["launch"]["args_append"] += list(ln.get("args_append") or [])
        out["launch"]["env"].update(ln.get("env") or {})
    return out


def _strings(params, prefix=""):
    for k, v in params.items():
        if isinstance(v, str):
            yield prefix + k, v
        elif isinstance(v, dict):
            yield from _strings(v, prefix + k + ".")
        elif isinstance(v, list):
            for i, x in enumerate(v):
                if isinstance(x, str):
                    yield "%s%s[%d]" % (prefix, k, i), x


def validate_shim(doc, schemas, shipped=False, file_stem=None):
    """(shim, None) or (None, reason). Never trusts `doc`."""
    if not isinstance(doc, dict):
        return None, "not-a-mapping"
    try:
        json.dumps(doc)
    except (TypeError, ValueError):
        return None, "not-plain-data"           # YAML dates, sets, ... are not JSON data
    errs = A.check(schemas.doc, doc, schemas)
    if errs:
        return None, "schema: " + errs[0]
    if file_stem is not None and doc["id"] != file_stem:
        return None, "id %r does not match the file name %r" % (doc["id"], file_stem)
    errs = []
    lk = doc.get("lock") or {}
    lc = doc.get("lifecycle")
    if not doc.get("steps") and not lk and not lc:
        errs.append("a shim without steps needs a lock or a lifecycle (a lock-only or lifecycle-only shim)")
    if lc:
        errs.extend(_check_lifecycle(lc, doc, shipped))
    if lk and not (lk.get("process") or lk.get("held_by")):
        errs.append("lock needs a process or a held_by")
    if doc.get("lock") is not None:
        pr = lk.get("process")
        if pr and not (pr.get("exe_glob") or pr.get("cmdline_globs") or pr.get("cgroup_globs")):
            errs.append("lock.process needs exe_glob, cmdline_globs or cgroup_globs")
    root_steps = 0
    for i, st in enumerate(doc.get("steps") or []):
        verb = step_verb(st)
        _static_check_step(st, shipped, "steps[%d].%s" % (i, verb), errs)
        if step_class(verb, st[verb]) == "root":
            root_steps += 1
    for i, st in enumerate(doc.get("cleanup") or []):
        verb = step_verb(st)
        p = st[verb]
        for field, tmpl in step_paths(verb, p):
            try:
                resolve_path(tmpl, _probe_ctx(), PATH_ROOTS[(verb, field)])
            except ShimError as e:
                errs.append("cleanup[%d].%s.%s: %s" % (i, verb, field, e))
        if step_class(verb, p) == "root":
            root_steps += 1
    if root_steps and doc.get("audit") is False:
        errs.append("audit cannot be turned off for a shim with root steps")
    if errs:
        return None, errs[0]
    doc = json.loads(json.dumps(doc))
    doc.setdefault("steps", [])
    doc["x-shipped"] = bool(shipped)
    return doc, None


class Loaded:
    """The result of loading both directories: `shims` {id: validated doc} and `report` [one entry per file]."""

    def __init__(self):
        self.shims = {}
        self.report = []


def _read_yaml_file(path, owner_uid=None):
    """(doc, None) or (None, reason). Admin files (`owner_uid` given) must be root-owned regular files, not group/other-writable."""
    if yaml is None:
        return None, "python3-yaml is not installed"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as e:
        return None, "cannot open: %s" % e.strerror
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, "not a regular file"
        if owner_uid is not None and (st.st_uid != owner_uid or st.st_mode & 0o022):
            return None, "not owned by root or writable by group/other"
        if st.st_size > SHIM_FILE_MAX:
            return None, "larger than %d bytes" % SHIM_FILE_MAX
        raw = os.read(fd, SHIM_FILE_MAX + 1)
    finally:
        os.close(fd)
    try:
        return yaml.safe_load(raw.decode("utf-8")), None
    except (yaml.YAMLError, UnicodeDecodeError, RecursionError, ValueError) as e:
        return None, "invalid YAML: %s" % str(e).splitlines()[0][:160]


def load_shims(schemas, shipped_dir=None, admin_dir=ADMIN_DIR, owner_uid=0):
    """Load the shipped shims, then the admin ones (same id replaces). Every file gets a report entry:
    {file, source: shipped|admin, id, ok, error, overrides}. An invalid file is skipped; the shim it would have replaced stays."""
    out = Loaded()
    for source, d, own in (("shipped", shipped_dir or default_shipped_dir(), None), ("admin", admin_dir, owner_uid)):
        try:
            names = sorted(n for n in os.listdir(d) if n.endswith((".yaml", ".yml")))
        except OSError:
            continue
        for n in names:
            path = os.path.join(d, n)
            ent = {"file": path, "source": source, "id": n.rsplit(".", 1)[0], "ok": False, "error": None, "overrides": False}
            doc, err = _read_yaml_file(path, own)
            if err is None:
                doc, err = validate_shim(doc, schemas, shipped=(source == "shipped"), file_stem=n.rsplit(".", 1)[0])
            if err is not None:
                ent["error"] = err
                log.warning("shim %s skipped: %s", path, err)
            else:
                ent["ok"], ent["id"] = True, doc["id"]
                if doc["id"] in out.shims:
                    ent["overrides"] = True
                doc["x-file"], doc["x-source"] = path, source
                out.shims[doc["id"]] = doc
            out.report.append(ent)
    return out


# -- matching, requirements, lock --------------------------------------------------------------------------------------------
class Probe:
    """What `requires` and `lock` look at. Replaceable in tests."""

    def __init__(self, proc_root="/proc", mountinfo="/proc/self/mountinfo", snapd_state="/var/lib/snapd/state.json", snap_bin="/snap/bin",
                 release=None, path=None, holds_dir="/run/edy-rdp-selkies-secret/shim-holds", trusted_uid=0):
        self.proc_root, self.mountinfo, self.snapd_state, self.snap_bin = proc_root, mountinfo, snapd_state, snap_bin
        self.holds_dir, self.trusted_uid = holds_dir, trusted_uid
        self._release = release
        self.path = path or os.environ.get("PATH", "/usr/bin:/bin")

    def kernel(self):
        r = self._release or os.uname().release
        m = re.match(r"^(\d+)\.(\d+)", r)
        return (int(m.group(1)), int(m.group(2))) if m else (0, 0)

    def fstype(self, path):
        """File system type of the mount holding `path` (longest mount-point prefix in mountinfo), or None."""
        best, typ = "", None
        try:
            with open(self.mountinfo, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    left, _, right = line.partition(" - ")
                    f = left.split()
                    if len(f) < 5 or not right:
                        continue
                    mp = f[4].encode().decode("unicode_escape") if "\\" in f[4] else f[4]
                    if (path == mp or path.startswith(mp.rstrip("/") + "/")) and len(mp) >= len(best):
                        best, typ = mp, right.split()[0]
        except OSError:
            return None
        return typ

    def snap_connected(self, snap, plug):
        try:
            with open(self.snapd_state, encoding="utf-8") as fh:
                conns = (json.load(fh).get("data") or {}).get("conns") or {}
        except (OSError, ValueError):
            return None
        for k, v in conns.items():
            left = k.split(" ")[0]
            if left == "%s:%s" % (snap, plug) and not (isinstance(v, dict) and v.get("undesired")):
                return True
        return False

    def snap_installed(self, snap):
        return os.path.exists(os.path.join(self.snap_bin, snap)) or os.path.isdir("/snap/%s/current" % snap)

    def which(self, cmd):
        for d in self.path.split(":"):
            p = os.path.join(d, cmd)
            if os.path.isfile(p) and os.access(p, os.X_OK):
                return p
        return None

    def processes(self):
        """[(uid, exe_or_argv0)] of the running processes (readable parts only)."""
        out = []
        try:
            names = os.listdir(self.proc_root)
        except OSError:
            return out
        for n in names:
            if not n.isdigit():
                continue
            d = os.path.join(self.proc_root, n)
            try:
                uid = os.stat(d).st_uid
            except OSError:
                continue
            exe = None
            try:
                exe = os.readlink(os.path.join(d, "exe"))
            except OSError:
                try:
                    with open(os.path.join(d, "cmdline"), "rb") as fh:
                        exe = fh.read(4096).split(b"\0")[0].decode("utf-8", "replace") or None
                except OSError:
                    pass
            if exe:
                out.append((uid, exe))
        return out

    def process_info(self):
        """[{uid, exe, cmdline, cgroup}] of the running processes, from what any account can read WITHOUT CAP_SYS_PTRACE: the owner of
        /proc/<pid> (uid), /proc/<pid>/cmdline (its first three words: the program, the script or subcommand it runs) and /proc/<pid>/cgroup (world
        readable). /proc/<pid>/exe is tried too but is only readable for our own uid or with ptrace rights, so a lock must not depend on it.
        The Steam bootstrap (steam.sh, the runtime, the updater) has no `ubuntu12_32/steam` exe yet; its cgroup (snap.steam.*) and its
        command line name the snap, which is why the lock matches those as well."""
        out = []
        try:
            names = os.listdir(self.proc_root)
        except OSError:
            return out
        for n in names:
            if not n.isdigit():
                continue
            d = os.path.join(self.proc_root, n)
            try:
                uid = os.stat(d).st_uid
            except OSError:
                continue
            exe = cmd = cg = ""
            try:
                exe = os.readlink(os.path.join(d, "exe"))
            except OSError:
                pass
            try:
                with open(os.path.join(d, "cmdline"), "rb") as fh:
                    words = fh.read(4096).split(b"\0")
                cmd = " ".join(w.decode("utf-8", "replace") for w in words[:3] if w)
            except OSError:
                pass
            try:
                with open(os.path.join(d, "cgroup"), "rb") as fh:
                    cg = fh.read(2048).decode("utf-8", "replace").replace("\n", " ")
            except OSError:
                pass
            if exe or cmd or cg:
                out.append({"uid": uid, "exe": exe or cmd.split(" ")[0], "cmdline": cmd, "cgroup": cg})
        return out

    def holds(self, name, owner_uid):
        """The lock records named `name` for `owner_uid` that the root unit wrote (shim-holds/<name>.<owner_uid>.<tag>.hold). A record
        counts only when it cannot have been written by the user: the folder and the file are regular (no symlink), owned by `trusted_uid`
        (root) and not accessible to group/other, and its content names the same lock and owner. Anything else is ignored."""
        out = []
        try:
            dfd = os.open(self.holds_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            return out
        try:
            dst = os.fstat(dfd)
            if dst.st_uid != self.trusted_uid or dst.st_mode & 0o077:
                return out
            for n in os.listdir(dfd):
                if not n.startswith("%s.%d." % (name, owner_uid)) or not n.endswith(".hold"):
                    continue
                try:
                    fd = os.open(n, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=dfd)
                except OSError:
                    continue
                try:
                    st = os.fstat(fd)
                    if not stat.S_ISREG(st.st_mode) or st.st_uid != self.trusted_uid or st.st_mode & 0o077 or st.st_size > 4096:
                        continue
                    doc = json.loads(os.read(fd, 4097).decode("utf-8"))
                except (OSError, ValueError):
                    continue
                finally:
                    os.close(fd)
                if isinstance(doc, dict) and doc.get("name") == name and doc.get("owner_uid") == owner_uid:
                    out.append(doc)
        except OSError:
            pass
        finally:
            os.close(dfd)
        return out


def matches(shim, ctx):
    m = shim.get("match") or {}
    if m.get("runs_in") and ctx.runs_in not in m["runs_in"]:
        return False
    app = m.get("app")
    sessions = m.get("session") or (["app"] if app else ["desktop", "app"])
    if ctx.session not in sessions:
        return False
    if app and ctx.session == "app":              # a desktop has no one application: `session: [desktop, ...]` must say so explicitly
        for k, want in app.items():
            if (ctx.app or {}).get(k) != want:
                return False
    return True


def check_requires(shim, ctx, probe, shims=None):
    """None when every requirement holds, else the first reason (a short sentence for the UI)."""
    for r in shim.get("requires") or []:
        (k, v), = r.items()
        if k == "kernel_idmap_mount":
            if probe.kernel() < (5, 12):
                return "needs kernel 5.12 or newer for idmapped mounts"
            t = probe.fstype(ctx.owner_home)
            if t != v:
                return "your home folder is on %s, not %s" % (t or "an unknown file system", v)
        elif k == "snap_plug_connected":
            snap, plug = v.split(":")
            c = probe.snap_connected(snap, plug)
            if c is None:
                return "cannot read the snap connections"
            if not c:
                return "the snap interface %s is not connected" % v
        elif k == "snap_installed":
            if not probe.snap_installed(v):
                return "the snap %s is not installed" % v
        elif k == "command":
            if not probe.which(v):
                return "%s is not installed" % v
        elif k == "shim_unavailable":
            other = (shims or {}).get(v)
            if other is not None and check_requires(other, ctx, probe, shims) is None:
                return "not needed: %s is available" % v
    return None


def _proc_matches(pr, info):
    """A process matches when ANY of the declared globs matches: exe, the first three words of the command line, or the cgroup."""
    if pr.get("exe_glob") and info.get("exe") and fnmatch.fnmatchcase(info["exe"], pr["exe_glob"]):
        return True
    if any(info.get("cmdline") and fnmatch.fnmatchcase(info["cmdline"], g) for g in pr.get("cmdline_globs") or []):
        return True
    return any(info.get("cgroup") and fnmatch.fnmatchcase(info["cgroup"], g) for g in pr.get("cgroup_globs") or [])


def check_lock(shim, ctx, probe):
    """None when free, else the shim's own message. Locked when (a) a matching process of the named account runs, or (b) `held_by`
    names a lock that a root-written, root-owned record holds for this owner (the other side's mount is active)."""
    lk = shim.get("lock")
    if not lk:
        return None
    pr = lk.get("process")
    if pr:
        uids = {"owner": {ctx.owner_uid}, "run_as": {ctx.run_uid}, "either": {ctx.owner_uid, ctx.run_uid}}[pr["uid"]]
        for info in probe.process_info():
            if info["uid"] in uids and _proc_matches(pr, info):
                return lk["message"]
    if lk.get("held_by") and probe.holds(lk["held_by"], ctx.owner_uid):
        return lk["message"]
    return None


def select(shims, ctx, toggles=None, probe=None, with_lock=True):
    """The shims matching `ctx` in (order, id) order, each with its state:
    {id, title, state: on|off|unavailable|locked, reason, user_toggle, enabled, source, file, root, shim}
    `toggles` = the app profile's {id: bool}."""
    probe = probe or Probe()
    toggles = toggles or {}
    out = []
    for sid in sorted(shims, key=lambda i: (shims[i].get("order", 100), i)):
        sh = shims[sid]
        if not matches(sh, ctx):
            continue
        tog = bool(sh.get("user_toggle"))
        enabled = bool(toggles.get(sid, sh.get("default_enabled", True))) if tog else True
        ent = {"id": sid, "title": sh["title"], "user_toggle": tog, "enabled": enabled, "state": "on", "reason": None,
               "source": sh.get("x-source"), "file": sh.get("x-file"), "shim": sh,
               "root": any(step_class(step_verb(s), s[step_verb(s)]) == "root" for s in (sh.get("steps") or []) + (sh.get("cleanup") or []))}
        if not enabled:
            ent["state"] = "off"
        else:
            why = check_requires(sh, ctx, probe, shims)
            if why:
                ent["state"], ent["reason"] = "unavailable", why
            elif with_lock:
                why = check_lock(sh, ctx, probe)
                if why:
                    ent["state"], ent["reason"] = "locked", why
        out.append(ent)
    return out


def public_entry(ent):
    """The JSON the page gets: no file contents beyond the fixed fields."""
    return {k: ent[k] for k in ("id", "title", "state", "reason", "user_toggle", "enabled", "source", "root")}


def steps_of(shim, which="steps", klass=None, stage=None, session=None):
    """[(verb, params)] of a shim's steps (or cleanup), filtered by privilege class, stage and the step's `when`."""
    out = []
    for s in shim.get(which) or []:
        v = step_verb(s)
        if session and (s.get("when") or {}).get("session") not in (None, session):
            continue
        if klass and step_class(v, s[v]) != klass:
            continue
        if stage and STAGE_OF.get(v) != stage:
            continue
        out.append((v, s[v]))
    return out
