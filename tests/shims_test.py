#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
"""The YAML + schema shim system (docs/SHIMS.md): schema/shim.json, shims/*.yaml, selkies/edy_rdp_shims.py (decide),
selkies/edy_rdp_shim_run.py (do), edy_rdp_vdf.py, the CLI and the one-shot root unit.

  * the schema is a valid draft 2020-12 schema (cross-checked with python3-jsonschema when present) and every shipped shim validates;
  * an invalid file (bad YAML, schema violation, wrong owner/mode, a symlink, a placeholder escape) is skipped and REPORTED, never
    partially applied, and never replaces the shipped shim of the same id;
  * the privilege split: a root verb is never run by the user runner and a user verb never by the root runner;
  * the lock (flock + process scan), the idmapped mount sequence (mocked kernel calls), its cleanup and reference counting, the
    `sync` fallback under the lock, the Steam VDF parser/writer, the golden start-script behaviour of the four modes.
Nothing touches the host: private temp directories, a recording stand-in for the mount calls."""
import fcntl
import json
import os
import pwd
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "selkies"))
sys.path.insert(0, os.path.join(ROOT, "tests", "golden"))
import edy_rdp_apps as A  # noqa: E402
import edy_rdp_shims as S  # noqa: E402
import edy_rdp_shim_run as R  # noqa: E402
import edy_rdp_vdf as V  # noqa: E402

try:
    import jsonschema
except ImportError:                                    # pragma: no cover
    jsonschema = None

SCHEMA_DIR = os.path.join(ROOT, "schema")
SHIPPED = os.path.join(ROOT, "shims")
SHIPPED_IDS = ["x11-env", "no-portals-login", "snap-xauth", "companion-activation-env", "firefox-selkies-profile", "hide-gnome-settings",
               "logoff-launcher", "steam-companion-profile", "steam-companion-profile-sync", "steam-shared-library", "steam-owner-lock", "virt-manager-lifecycle"]
ME = os.getuid()


def schemas():
    return S.ShimSchemas(SCHEMA_DIR)


def shipped():
    return S.load_shims(schemas(), SHIPPED, None)


class Pw:
    def __init__(self, uid, name, home, gid=None):
        self.pw_uid, self.pw_name, self.pw_dir, self.pw_gid = uid, name, home, gid if gid is not None else uid


class World:
    """Two accounts (owner and Separate account) with real private home folders, and a recording stand-in for the kernel mount calls."""

    def __init__(self, case):
        self.t = tempfile.mkdtemp(prefix="edy-shims-test-")
        case.addCleanup(subprocess.run, ["rm", "-rf", self.t])
        self.owner_uid, self.run_uid = 1101, 1102
        self.owner_home = os.path.join(self.t, "home", "alice")
        self.run_home = os.path.join(self.t, "home", "alice-selkies")
        self.shared = os.path.join(self.t, "shared")
        self.secret = os.path.join(self.t, "secret")
        self.rt = os.path.join(self.t, "run-user")
        for d in (self.owner_home, self.run_home, self.shared, self.secret, os.path.join(self.rt, str(self.run_uid))):
            os.makedirs(d, mode=0o755)
        os.chmod(self.secret, 0o700)
        self.mapping = {self.owner_uid: (self.run_uid, "alice-selkies")}

    def getpwuid(self, uid):
        if uid == self.owner_uid:
            return Pw(uid, "alice", self.owner_home)
        if uid == self.run_uid:
            return Pw(uid, "alice-selkies", self.run_home)
        raise KeyError(uid)

    def ctx(self, session="app", app=None, runs_in="companion"):
        app = app if app is not None else {"exec": "steam", "snap": "steam", "desktop_id": None, "profile_id": "steam"}
        c = S.Ctx.build(self.owner_uid, self.run_uid, session, "steam" if session == "app" else None, None, self.getpwuid, self.rt, self.shared)
        c.app = app
        c.runs_in = runs_in
        return c

    def plan(self, tag, ids, toggles=None, session="app", app_id="steam"):
        doc = {"v": 1, "owner_uid": self.owner_uid, "run_uid": self.run_uid, "session": session, "app_id": app_id if session == "app" else None,
               "app": {"exec": "steam", "snap": "steam", "desktop_id": None, "profile_id": "steam"}, "ids": ids, "toggles": toggles or {}}
        p = os.path.join(self.secret, tag + ".shims.json")
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(doc, fh)
        return p


class FakeOps:
    """Records what the mount code asks the kernel for; every descriptor is a number nobody can open."""

    def __init__(self):
        self.calls, self._n, self.mounted, self.next_mnt = [], 100, {}, 500

    def _fd(self, what):
        self._n += 1
        self.calls.append((what, self._n))
        return self._n

    def open_dir(self, root, parts, **kw):
        fd = self._fd("open_dir")
        self.calls[-1] = ("open_dir", os.path.join(root, *parts) if parts else root, kw.get("create", False))
        self.last_open = os.path.join(root, *parts) if parts else root
        self.fdpath = getattr(self, "fdpath", {})
        self.fdpath[fd] = self.last_open
        return fd

    def clone_tree(self, fd):
        n = self._fd("clone_tree")
        self.calls[-1] = ("clone_tree", self.fdpath[fd])
        self.fdpath[n] = self.fdpath[fd]
        return n

    def make_userns(self, ou, ru, og, rg):
        n = self._fd("make_userns")
        self.calls[-1] = ("make_userns", ou, ru, og, rg)
        return n

    def set_idmap(self, tree, ufd):
        self.calls.append(("set_idmap", self.fdpath[tree]))

    def set_readonly(self, tree):
        self.calls.append(("set_readonly", self.fdpath[tree]))

    def attach(self, tree, target):
        src, dst = self.fdpath[tree], self.fdpath[target]
        self.calls.append(("attach", src, dst))
        self.next_mnt += 1
        self.mounted[dst] = (self.next_mnt, src)

    def mnt_id(self, fd):
        p = self.fdpath.get(fd)
        if p not in self.mounted:
            raise OSError("not a mount point")
        return self.mounted[p][0]

    def detach(self, fd):
        p = self.fdpath[fd]
        self.calls.append(("detach", p))
        self.mounted.pop(p, None)

    def close(self, fd):
        pass

    def names(self):
        return [c[0] for c in self.calls]

    def is_mounted(self, path):                    # the mount table the cleanup consults, not the return code of detach
        return path in self.mounted


class FakeProbe(S.Probe):
    def __init__(self, kernel=(6, 8), fs="ext4", connected=True, procs=(), installed=True, holds=()):
        self._k, self._fs, self._c, self._p, self._i = kernel, fs, connected, list(procs), installed
        self._h = list(holds)

    def kernel(self):
        return self._k

    def fstype(self, path):
        return self._fs

    def snap_connected(self, snap, plug):
        return self._c

    def snap_installed(self, snap):
        return self._i

    def which(self, cmd):
        return "/usr/bin/" + cmd

    def processes(self):
        return [(p[0], p[1]) for p in self._p]

    def process_info(self):
        out = []
        for p in self._p:
            out.append({"uid": p[0], "exe": p[1], "cmdline": p[2] if len(p) > 2 else "", "cgroup": p[3] if len(p) > 3 else ""})
        return out

    def holds(self, name, owner_uid):
        return [h for h in getattr(self, "_h", []) if h["name"] == name and h["owner_uid"] == owner_uid]


STEAM_EXE = "/home/alice/snap/steam/common/.local/share/Steam/ubuntu12_32/steam"


# ===================================================================================================================
class SchemaAndShippedShims(unittest.TestCase):
    def test_the_schema_is_a_valid_2020_12_document_with_its_marker(self):
        d = json.load(open(os.path.join(SCHEMA_DIR, "shim.json")))
        self.assertEqual(d["$id"], "edy-rdp:schema:shim")
        self.assertEqual(d["$schema"], "https://json-schema.org/draft/2020-12/schema")
        self.assertFalse(d["additionalProperties"])
        if jsonschema is not None:
            jsonschema.Draft202012Validator.check_schema(d)

    def test_every_shipped_shim_validates_and_the_set_is_the_documented_one(self):
        loaded = shipped()
        self.assertEqual(sorted(loaded.shims), sorted(SHIPPED_IDS))
        self.assertEqual([r for r in loaded.report if not r["ok"]], [])
        self.assertTrue(all(s["x-source"] == "shipped" for s in loaded.shims.values()))
        for sid, sh in loaded.shims.items():
            self.assertTrue(os.path.basename(sh["x-file"]).startswith(sid), sid)

    @unittest.skipIf(jsonschema is None, "python3-jsonschema not installed")
    def test_the_in_repo_checker_and_jsonschema_agree_on_shipped_and_broken_documents(self):
        sch = schemas()
        v = jsonschema.Draft202012Validator(sch.doc)
        good = [json.loads(json.dumps(__import__("yaml").safe_load(open(os.path.join(SHIPPED, n))))) for n in os.listdir(SHIPPED)]
        for d in good:
            self.assertEqual(list(v.iter_errors(d)), [], d["id"])
            self.assertEqual(A.check(sch.doc, d, sch), [], d["id"])
        base = good[0]
        for bad in (dict(base, extra=1), dict(base, id="Bad_ID"), dict(base, steps=[]), dict(base, steps=[{"nonsense": {}}]),
                    dict(base, steps=[{"env": {"set": {}}, "link": {}}])):
            self.assertTrue(list(v.iter_errors(bad)), bad.get("id"))
            self.assertTrue(A.check(sch.doc, bad, sch), bad.get("id"))

    def test_the_schema_names_the_files_that_read_it(self):
        d = json.load(open(os.path.join(SCHEMA_DIR, "shim.json")))
        files = {r["file"] for r in d.get("x-refs", [])}
        self.assertTrue(files >= {"selkies/edy_rdp_shims.py", "selkies/edy_rdp_shim_run.py"}, files)
        for f in files:
            self.assertTrue(os.path.exists(os.path.join(ROOT, f)), f)

    def test_the_verbs_are_a_fixed_list_with_no_shell_verb(self):
        d = json.load(open(os.path.join(SCHEMA_DIR, "shim.json")))
        verbs = set()
        for br in d["$defs"]["verbs_apply"]["oneOf"]:
            verbs |= {k for k in br["properties"] if k != "when"}
        self.assertEqual(verbs, {"env", "xauth", "wrapper", "profile_dir", "link", "idmap_mount", "bind_ro", "copy", "sync", "activation_env",
                                 "desktop_override", "panel_launcher", "steam_library"})
        self.assertFalse(verbs & {"shell", "run", "exec", "command", "sh", "script"})


# ===================================================================================================================
class Lifecycle(unittest.TestCase):
    """schema/shim.json `lifecycle`: launch args/env, end_when, on_end, grace (docs/SHIMS.md)."""

    def doc(self, **lc):
        return {"id": "lc-test", "title": "t", "match": {"app": {"exec": "virt-manager"}}, "lifecycle": lc}

    def test_a_lifecycle_only_shim_validates_and_bad_ones_are_refused(self):
        ok, why = S.validate_shim(self.doc(end_when="last-window-closed", grace=5, launch={"args_append": ["--no-fork"]}), schemas(), shipped=True)
        self.assertIsNone(why); self.assertEqual(ok["steps"], [])
        for bad, frag in ((dict(end_when="dbus-name-lost"), "needs dbus_name"), (dict(end_when="sometime"), "schema"), (dict(grace=9999), "schema"),
                          (dict(dbus_name="org.x.Y"), "only used by"), (dict(launch={"env": {"LD_PRELOAD": "x"}}), "never allowed"),
                          (dict(on_end="explode"), "schema")):
            self.assertEqual(S.validate_shim(self.doc(**bad), schemas(), shipped=True)[0], None, bad)
            self.assertIn(frag, S.validate_shim(self.doc(**bad), schemas(), shipped=True)[1], bad)
        d = self.doc(end_when="last-window-closed"); d["match"] = {"runs_in": ["login"]}
        self.assertIn("needs match.app", S.validate_shim(d, schemas(), shipped=True)[1])

    def test_the_merge_and_the_launch_plan(self):
        a = {"state": "on", "enabled": True, "shim": {"lifecycle": {"end_when": "last-window-closed", "grace": 7, "launch": {"args_append": ["--a"], "env": {"X_A": "1"}}}}}
        b = {"state": "on", "enabled": True, "shim": {"lifecycle": {"on_end": "keep-popout-with-message", "launch": {"args_append": ["--b"]}}}}
        off = {"state": "off", "enabled": False, "shim": {"lifecycle": {"end_when": "dbus-name-lost", "dbus_name": "a.b"}}}
        lc = S.lifecycle_of([a, off, b])
        self.assertEqual((lc["end_when"], lc["grace"], lc["on_end"]), ("last-window-closed", 7, "keep-popout-with-message"))
        self.assertEqual(lc["launch"], {"args_append": ["--a", "--b"], "env": {"X_A": "1"}})
        self.assertEqual(S.lifecycle_of([])["end_when"], "process-group-exit")
        plan = R.LaunchPlan(); plan.lifecycle = lc
        self.assertEqual(plan.argv(["/usr/bin/virt-manager", "-c", "qemu:///system"], "/nonexistent"), ["/usr/bin/virt-manager", "-c", "qemu:///system", "--a", "--b"])

    def test_the_shipped_virt_manager_shim_matches_its_exec_and_nothing_else(self):
        sh = shipped().shims["virt-manager-lifecycle"]
        self.assertEqual(sh["lifecycle"]["end_when"], "last-window-closed"); self.assertEqual(sh["lifecycle"]["launch"]["args_append"], ["--no-fork"])
        ctx = S.Ctx.build(os.getuid(), os.getuid(), "app", "vmm", {"command": ["virt-manager"], "id": "vmm"}, pwd.getpwuid, "/run/user", lenient_owner=True)
        self.assertTrue(S.matches(sh, ctx))
        ctx2 = S.Ctx.build(os.getuid(), os.getuid(), "app", "ed", {"command": ["gedit"], "id": "ed"}, pwd.getpwuid, "/run/user", lenient_owner=True)
        self.assertFalse(S.matches(sh, ctx2))
        ctx3 = S.Ctx.build(os.getuid(), os.getuid(), "desktop", None, None, pwd.getpwuid, "/run/user", lenient_owner=True)
        self.assertFalse(S.matches(sh, ctx3))


class Loading(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="edy-shims-load-")
        self.addCleanup(subprocess.run, ["rm", "-rf", self.d])
        self.admin = os.path.join(self.d, "shims.d")
        os.mkdir(self.admin, 0o755)

    def put(self, name, text, mode=0o644):
        p = os.path.join(self.admin, name)
        with open(p, "w") as fh:
            fh.write(text)
        os.chmod(p, mode)
        return p

    def load(self):
        return S.load_shims(schemas(), SHIPPED, self.admin, ME)

    GOOD = "id: my-env\ntitle: Mine\nsteps:\n  - env: {set: {MY_VAR: '1'}}\n"

    def test_a_valid_admin_shim_is_added_and_reported(self):
        self.put("my-env.yaml", self.GOOD)
        r = self.load()
        self.assertIn("my-env", r.shims)
        self.assertEqual(r.shims["my-env"]["x-source"], "admin")
        row = [x for x in r.report if x["id"] == "my-env"][0]
        self.assertTrue(row["ok"]); self.assertEqual(row["source"], "admin")

    def test_an_admin_file_with_the_id_of_a_shipped_one_replaces_it(self):
        self.put("x11-env.yaml", "id: x11-env\ntitle: Replaced\nsteps:\n  - env: {set: {MY_VAR: '1'}}\n")
        r = self.load()
        self.assertEqual(r.shims["x11-env"]["title"], "Replaced")
        self.assertTrue([x for x in r.report if x["source"] == "admin"][0]["overrides"])

    def test_bad_yaml_is_skipped_reported_and_the_shipped_shim_stays(self):
        self.put("x11-env.yaml", "id: [unclosed\n  - : :")
        r = self.load()
        bad = [x for x in r.report if x["source"] == "admin"][0]
        self.assertFalse(bad["ok"]); self.assertIn("YAML", bad["error"])
        self.assertEqual(r.shims["x11-env"]["x-source"], "shipped")

    def test_schema_violations_are_skipped_and_the_reason_is_named(self):
        cases = {"extra-key.yaml": "id: extra-key\ntitle: T\nsteps:\n  - env: {set: {A: '1'}}\nbonus: true\n",
                 "no-steps.yaml": "id: no-steps\ntitle: T\nsteps: []\n",
                 "shell.yaml": "id: shell\ntitle: T\nsteps:\n  - shell: {cmd: 'rm -rf /'}\n",
                 "wrong-id.yaml": "id: another\ntitle: T\nsteps:\n  - env: {set: {A: '1'}}\n",
                 "date.yaml": "id: date\ntitle: T\norder: 2020-01-01\nsteps:\n  - env: {set: {A: '1'}}\n",
                 "list.yaml": "- a\n- b\n"}
        for n, text in cases.items():
            self.put(n, text)
        r = self.load()
        for n in cases:
            row = [x for x in r.report if x["file"].endswith("/" + n)][0]
            self.assertFalse(row["ok"], n); self.assertTrue(row["error"], n)
        self.assertEqual(sorted(r.shims), sorted(SHIPPED_IDS), "nothing partially applied")

    def test_admin_file_with_the_wrong_owner_mode_size_or_type_is_refused(self):
        self.put("loose.yaml", self.GOOD.replace("my-env", "loose"), 0o666)
        self.put("big.yaml", "id: big\ntitle: " + "x" * 70000 + "\nsteps:\n  - env: {set: {A: '1'}}\n")
        os.symlink(self.put("target.yaml", self.GOOD.replace("my-env", "target")), os.path.join(self.admin, "linked.yaml"))
        r = S.load_shims(schemas(), SHIPPED, self.admin, ME)
        by = {os.path.basename(x["file"]): x for x in r.report if x["source"] == "admin"}
        self.assertFalse(by["loose.yaml"]["ok"]); self.assertFalse(by["big.yaml"]["ok"]); self.assertFalse(by["linked.yaml"]["ok"])
        self.assertTrue(by["target.yaml"]["ok"])
        other = S.load_shims(schemas(), SHIPPED, self.admin, ME + 1)       # files not owned by the required owner
        self.assertFalse(any(x["ok"] for x in other.report if x["source"] == "admin"))

    def test_without_pyyaml_every_file_is_reported_not_loaded_and_nothing_is_guessed(self):
        with mock.patch.object(S, "yaml", None):
            r = S.load_shims(schemas(), SHIPPED, self.admin, ME)
        self.assertEqual(r.shims, {})
        self.assertTrue(r.report and all((not x["ok"]) and "python3-yaml" in x["error"] for x in r.report))

    def test_yaml_is_read_with_safe_load_only(self):
        src = open(os.path.join(ROOT, "selkies", "edy_rdp_shims.py")).read()
        self.assertIn("yaml.safe_load(", src)
        self.assertNotRegex(src, r"yaml\.(load|full_load|unsafe_load)\(")
        self.put("evil.yaml", "id: evil\ntitle: !!python/object/apply:os.system ['true']\nsteps:\n  - env: {set: {A: '1'}}\n")
        row = [x for x in self.load().report if x["file"].endswith("evil.yaml")][0]
        self.assertFalse(row["ok"])

    def test_a_shim_that_sets_a_reserved_variable_is_refused_unless_it_is_shipped_and_allowed_to(self):
        for name, var in (("a", "DISPLAY"), ("b", "LD_PRELOAD"), ("c", "EDY_RDP_SELKIES_BIN"), ("d", "GDK_BACKEND"), ("e", "XDG_SESSION_ID")):
            self.put(name + ".yaml", "id: %s\ntitle: T\nsteps:\n  - env: {set: {%s: x}}\n" % (name, var))
        r = self.load()
        for n in "abcde":
            self.assertFalse([x for x in r.report if x["file"].endswith("/%s.yaml" % n)][0]["ok"], n)
        self.assertEqual(shipped().shims["x11-env"]["steps"][0]["env"]["set"]["GDK_BACKEND"], "x11")   # the shipped x11-env may

    def test_audit_cannot_be_switched_off_for_a_shim_with_root_steps(self):
        text = ("id: rooty\ntitle: T\naudit: false\nmatch: {runs_in: [companion]}\nsteps:\n  - idmap_mount:\n"
                "      source: '{owner_home}/a'\n      target: '{run_home}/a'\n      map: owner->run_as\n")
        self.put("rooty.yaml", text)
        row = [x for x in self.load().report if x["file"].endswith("rooty.yaml")][0]
        self.assertFalse(row["ok"]); self.assertIn("audit", row["error"])


# ===================================================================================================================
class PlaceholdersAndPaths(unittest.TestCase):
    def setUp(self):
        self.w = World(self)
        self.ctx = self.w.ctx()

    def test_only_the_documented_placeholders_exist(self):
        self.assertEqual(set(S.PLACEHOLDERS), {"owner_home", "run_home", "uid", "run_uid", "owner", "runtime_dir", "app_id", "display"})
        self.assertLessEqual(set(self.ctx.values()), set(S.PLACEHOLDERS))
        for ph in ("{HOME}", "{home}", "{env:PATH}", "{owner_home!r}", "{0}", "{owner_home.__class__}", "{}"):
            with self.assertRaises(S.ShimError, msg=ph):
                S.expand("{run_home}/x/" + ph, self.ctx)

    def test_a_placeholder_with_no_value_here_is_an_error_not_an_empty_string(self):
        d = self.w.ctx(session="desktop")
        with self.assertRaises(S.ShimError):
            S.expand("{runtime_dir}/x-{app_id}", d)

    def test_dot_dot_empty_and_relative_components_are_refused(self):
        for p in ("{run_home}/../bob/x", "{run_home}/a/../../b", "{run_home}//x", "{run_home}/./x", "relative/x", "{run_home}/x\0y"):
            with self.assertRaises(S.ShimError, msg=p):
                S.resolve_path(p, self.ctx, ("run_home",))

    def test_a_path_must_sit_inside_the_roots_its_field_allows(self):
        S.resolve_path("{run_home}/a/b", self.ctx, ("run_home",))
        S.resolve_path("{runtime_dir}/x", self.ctx, ("run_home", "runtime_dir"))
        for p in ("/etc/passwd", "/home/someone-else/.ssh", "{owner_home}/x", "/mnt/edy-rdp-shared/other/x", "{run_home}-evil/x", "/"):
            with self.assertRaises(S.ShimError, msg=p):
                S.resolve_path(p, self.ctx, ("run_home",))

    def test_every_path_field_of_every_verb_has_an_allowed_root_list_and_no_root_is_a_system_folder(self):
        for (verb, field), roots in S.PATH_ROOTS.items():
            self.assertTrue(roots, (verb, field))
            self.assertLessEqual(set(roots), {"owner_home", "run_home", "runtime_dir", "shared"})

    def test_another_users_home_is_never_reachable_through_a_placeholder_or_a_literal(self):
        other = self.w.owner_home.replace("alice", "carol")
        for field in (("link", "path"), ("copy", "to"), ("idmap_mount", "target"), ("profile_dir", "path"), ("remove", "path")):
            with self.assertRaises(S.ShimError):
                S.resolve_path(other + "/x", self.ctx, S.PATH_ROOTS[field])

    def test_a_shim_whose_step_path_leaves_its_roots_does_not_load(self):
        for step in ("link: {path: '/etc/cron.d/x', target: '{run_home}/a'}", "copy: {from: '{owner_home}/../x', to: '{run_home}/a'}",
                     "profile_dir: {path: '/root/x', kind: dir}", "idmap_mount: {source: '{run_home}/a', target: '{run_home}/b', map: owner->run_as}"):
            doc = {"id": "p", "title": "T", "match": {"runs_in": ["companion"]}, "steps": [__import__("yaml").safe_load("{" + step + "}")]}
            sh, why = S.validate_shim(doc, schemas())
            self.assertIsNone(sh, step); self.assertTrue(why, step)

    def test_a_symlink_inside_an_allowed_root_is_not_followed(self):
        import edy_rdp_mounts as M
        os.makedirs(os.path.join(self.w.run_home, "real"))
        os.symlink("/etc", os.path.join(self.w.run_home, "alias"))
        fd = M.open_dir_nofollow(self.w.run_home, ["real"])
        os.close(fd)
        with self.assertRaises(OSError):
            M.open_dir_nofollow(self.w.run_home, ["alias"])
        with self.assertRaises(OSError):
            R.verb_link({"path": "{run_home}/alias/inner", "target": "{run_home}/real"}, self.ctx)
        self.assertFalse(os.path.exists("/etc/inner"))

    def test_a_symlink_swapped_in_for_the_target_leaf_is_not_followed_by_the_user_verbs(self):
        os.makedirs(os.path.join(self.w.run_home, "d"))
        os.symlink("/tmp", os.path.join(self.w.run_home, "d", "leaf"))
        with self.assertRaises(OSError):
            R.verb_profile_dir_user({"path": "{run_home}/d/leaf/sub", "kind": "dir"}, self.ctx)


# ===================================================================================================================
class PrivilegeSplit(unittest.TestCase):
    def setUp(self):
        self.w = World(self)
        self.ctx = self.w.ctx()

    def test_each_shipped_step_has_exactly_one_class_and_the_root_ones_are_the_mount_family(self):
        loaded = shipped()
        seen = {}
        for sid, sh in loaded.shims.items():
            for which in ("steps", "cleanup"):
                for v, p in S.steps_of(sh, which):
                    seen.setdefault(sid, set()).add((v, S.step_class(v, p)))
        self.assertIn(("idmap_mount", "root"), seen["steam-companion-profile"])
        self.assertIn(("unmount", "root"), seen["steam-companion-profile"])
        self.assertIn(("sync", "root"), seen["steam-companion-profile-sync"])
        self.assertTrue({c for _v, c in seen["steam-shared-library"]} == {"root"})
        for sid in ("x11-env", "no-portals-login", "snap-xauth", "companion-activation-env", "firefox-selkies-profile", "hide-gnome-settings", "logoff-launcher"):
            self.assertEqual({c for _v, c in seen[sid]}, {"user"}, sid)

    def test_the_root_runner_refuses_every_user_class_step(self):
        for v, p in (("env", {"set": {"A": "1"}}), ("xauth", {"copy_to": "{runtime_dir}/x"}), ("link", {"path": "{run_home}/a", "target": "{run_home}/b"}),
                     ("wrapper", {}), ("desktop_override", {"id": "a.desktop"}), ("panel_launcher", {"id": "x"}), ("activation_env", {}),
                     ("copy", {"from": "{run_home}/a", "to": "{run_home}/b"}), ("sync", {"from": "{run_home}/a", "to": "{run_home}/b", "paths": ["x"]}),
                     ("profile_dir", {"path": "{run_home}/a", "kind": "dir"})):
            self.assertEqual(S.step_class(v, p), "user", v)
            with self.assertRaises(S.ShimError, msg=v):
                R.run_root_step(v, p, self.ctx, FakeOps(), R.RootState(self.w.secret, "t"), "x")

    def test_the_user_runner_refuses_every_root_class_step(self):
        for v, p in (("idmap_mount", {"source": "{owner_home}/a", "target": "{run_home}/a", "map": "owner->run_as"}),
                     ("bind_ro", {"source": "{owner_home}/a", "target": "{run_home}/a"}),
                     ("steam_library", {"library": "/mnt/edy-rdp-shared/{owner}/L", "vdf": ["{run_home}/v.vdf"]}),
                     ("sync", {"from": "{owner_home}/a", "to": "{run_home}/a", "paths": ["x"], "chown": "run_as"}),
                     ("copy", {"from": "{owner_home}/a", "to": "{run_home}/b"}),
                     ("profile_dir", {"path": "/mnt/edy-rdp-shared/{owner}/x", "kind": "dir", "group": "owner"})):
            self.assertEqual(S.step_class(v, p), "root", v)
            with self.assertRaises(S.ShimError, msg=v):
                R.run_user_step_refused(v, p)

    def test_the_user_stages_never_run_a_root_step_of_an_active_shim(self):
        entries = S.select(shipped().shims, self.w.ctx(), {}, FakeProbe(), with_lock=False)
        self.assertIn("steam-companion-profile", [e["id"] for e in entries])
        for stage in (None, "env", "display", "reap", "launch"):
            for e in R._active(entries):
                for v, p in R._steps(e, "user", stage, session="app"):
                    self.assertEqual(S.step_class(v, p), "user")
        user_verbs = {v for e in R._active(entries) for v, _p in R._steps(e, "user", None, session="app")}
        self.assertFalse(user_verbs & set(S.ROOT_VERBS))

    def test_the_root_unit_does_not_run_without_root_or_for_a_bad_tag(self):
        cli = os.path.join(ROOT, "selkies", "edy-rdp-selkies-shim.py")
        for args in (["root", "apply", "1102-app-steam"], ["root", "apply", "../x"], ["root", "explode", "u1"], ["root"]):
            r = subprocess.run([sys.executable, cli] + args, capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 2, (args, r.stderr))

    def test_no_shim_verb_runs_a_shell_or_an_arbitrary_program(self):
        for n in ("edy_rdp_shim_run.py", "edy_rdp_shims.py", "edy_rdp_mounts.py"):
            src = open(os.path.join(ROOT, "selkies", n)).read()
            self.assertNotRegex(src, r"shell\s*=\s*True|os\.system\(|os\.popen\(", n)


# ===================================================================================================================
class LockBehaviour(unittest.TestCase):
    def setUp(self):
        self.w = World(self)
        self.shims = shipped().shims
        self.sh = self.shims["steam-companion-profile"]

    def test_a_running_steam_of_either_account_locks_the_shim_with_its_own_message(self):
        for uid in (self.w.owner_uid, self.w.run_uid):
            why = S.check_lock(self.sh, self.w.ctx(), FakeProbe(procs=[(uid, STEAM_EXE)]))
            self.assertEqual(why, self.sh["lock"]["message"], uid)

    def test_other_processes_and_other_users_do_not_lock(self):
        for procs in ([], [(self.w.owner_uid, "/usr/bin/bash")], [(4242, STEAM_EXE)], [(self.w.owner_uid, "/x/steam")]):
            self.assertIsNone(S.check_lock(self.sh, self.w.ctx(), FakeProbe(procs=procs)), procs)

    def test_select_reports_locked_and_a_disabled_shim_is_off_not_locked(self):
        p = FakeProbe(procs=[(self.w.owner_uid, STEAM_EXE)])
        st = {e["id"]: e for e in S.select(self.shims, self.w.ctx(), {}, p)}
        self.assertEqual(st["steam-companion-profile"]["state"], "locked")
        st = {e["id"]: e for e in S.select(self.shims, self.w.ctx(), {"steam-companion-profile": False}, p)}
        self.assertEqual(st["steam-companion-profile"]["state"], "off")

    def test_the_apply_takes_the_flock_so_two_launches_cannot_both_pass(self):
        self.w.plan("1102-app-steam", ["steam-companion-profile"])
        ops = FakeOps()
        held = R.LockFile(os.path.join(self.w.secret, "shim-locks"), "steam-companion-profile-%d.lock" % self.w.owner_uid)
        try:
            other = os.open(os.path.join(self.w.secret, "shim-locks", "steam-companion-profile-%d.lock" % self.w.owner_uid), os.O_RDWR)
            with self.assertRaises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.close(other)
        finally:
            held.release()
        rc, res = R.apply_root("1102-app-steam", self.w.secret, self.shims, self.w.mapping, ops, FakeProbe(), self.w.getpwuid, self.w.shared,
                               runtime_root=self.w.rt, plan_owner=ME)
        self.assertEqual(rc, 0, res)
        again = os.open(os.path.join(self.w.secret, "shim-locks", "steam-companion-profile-%d.lock" % self.w.owner_uid), os.O_RDWR)
        fcntl.flock(again, fcntl.LOCK_EX | fcntl.LOCK_NB)         # released after the apply
        os.close(again)

    def test_apply_refuses_when_steam_runs_and_changes_nothing(self):
        self.w.plan("1102-app-steam", ["steam-companion-profile"])
        ops = FakeOps()
        rc, res = R.apply_root("1102-app-steam", self.w.secret, self.shims, self.w.mapping, ops,
                               FakeProbe(procs=[(self.w.owner_uid, STEAM_EXE)]), self.w.getpwuid, self.w.shared, runtime_root=self.w.rt, plan_owner=ME)
        self.assertEqual(rc, 3); self.assertEqual(res["reason"], "locked"); self.assertEqual(res["shim"], "steam-companion-profile")
        self.assertEqual(ops.calls, [])
        self.assertFalse(os.path.exists(os.path.join(self.w.secret, "shim-state", "1102-app-steam.json")) and ops.mounted)


# ===================================================================================================================
class SteamLockBothWays(unittest.TestCase):
    """The lock in both directions: the Separate account's Steam HOLDS lock `steam` while its mount is active (a root-only record), and the
    owner's own login launch is refused while it is held; the process check also sees the Steam bootstrap."""
    TAG = "1102-app-steam"
    MSG = "Steam is running in your Separate account; close it there first."

    def setUp(self):
        self.w = World(self)
        self.shims = shipped().shims
        os.makedirs(os.path.join(self.w.owner_home, "snap/steam/common/.local/share/Steam"))
        self.ops = FakeOps()
        self.holds = os.path.join(self.w.secret, "shim-holds")
        self.procs = tempfile.mkdtemp(prefix="edy-shims-proc-")
        self.addCleanup(subprocess.run, ["rm", "-rf", self.procs])

    def probe(self):
        class P(S.Probe):                                   # real /proc and holds readers, a host where the shim requirements are met
            def kernel(self): return (6, 8)
            def fstype(self, path): return "ext4"
            def snap_connected(self, snap, plug): return True
        return P(proc_root=self.procs, holds_dir=self.holds, trusted_uid=ME)

    def apply(self):
        self.w.plan(self.TAG, ["steam-companion-profile"])
        return R.apply_root(self.TAG, self.w.secret, self.shims, self.w.mapping, self.ops, FakeProbe(), self.w.getpwuid, self.w.shared,
                            runtime_root=self.w.rt, plan_owner=ME)

    def cleanup(self):
        return R.cleanup_root(self.TAG, self.w.secret, self.shims, self.w.mapping, self.ops, self.w.getpwuid, self.w.shared, runtime_root=self.w.rt)

    def login_state(self, **kw):
        ents = S.select(self.shims, self.w.ctx(runs_in="login", **kw), {}, self.probe())
        return {e["id"]: e for e in ents}

    def fake_proc(self, pid, cmdline, cgroup="0::/user.slice/user-1000.slice/session-1.scope\n", uid_ok=True):
        d = os.path.join(self.procs, str(pid))
        os.makedirs(d)
        open(os.path.join(d, "cmdline"), "wb").write("\0".join(cmdline).encode() + b"\0")
        open(os.path.join(d, "cgroup"), "w").write(cgroup)

    # -- the shipped lock-only shim ----------------------------------------------------------------------------------------------
    def test_the_owner_lock_is_a_shipped_lock_only_shim_for_a_login_steam_that_the_user_cannot_toggle(self):
        sh = self.shims["steam-owner-lock"]
        self.assertEqual(sh["match"], {"app": {"snap": "steam"}, "runs_in": ["login"]})
        self.assertEqual(sh["steps"], [])
        self.assertFalse(sh["user_toggle"])
        self.assertEqual(sh["lock"], {"held_by": "steam", "message": self.MSG})
        self.assertEqual(self.shims["steam-companion-profile"]["lock"]["hold"], "steam")
        self.assertEqual(self.shims["steam-companion-profile-sync"]["lock"]["hold"], "steam")

    def test_a_login_steam_launch_is_refused_while_the_companion_mount_lock_is_held(self):
        self.assertEqual(self.login_state()["steam-owner-lock"]["state"], "on")
        rc, res = self.apply()
        self.assertEqual(rc, 0, res)
        ent = self.login_state()["steam-owner-lock"]
        self.assertEqual((ent["state"], ent["reason"]), ("locked", self.MSG))
        self.assertEqual(stat.S_IMODE(os.stat(self.holds).st_mode), 0o700)
        (name,) = os.listdir(self.holds)
        self.assertEqual(name, "steam.%d.%s.hold" % (self.w.owner_uid, self.TAG))
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.holds, name)).st_mode), 0o600)

    def test_the_lock_is_held_without_any_process_and_freed_by_cleanup(self):
        self.apply()
        self.assertEqual(os.listdir(self.procs), [], "no Steam process exists at all (it is still bootstrapping)")
        self.assertEqual(self.login_state()["steam-owner-lock"]["state"], "locked")
        self.assertEqual(self.cleanup(), 0)
        self.assertEqual(os.listdir(self.holds), [])
        self.assertEqual(self.login_state()["steam-owner-lock"]["state"], "on", "allowed after cleanup")

    # -- the hold outlives a mount that is still there --------------------------------------------------------------------------
    def dst(self):
        return os.path.join(self.w.run_home, "snap/steam/common/.local/share/Steam")

    def test_a_failed_unmount_keeps_the_hold_the_state_and_fails_the_stop_loudly(self):
        self.assertEqual(self.apply()[0], 0)
        real = self.ops.detach
        def boom(fd):
            raise OSError(16, "Device or resource busy")
        self.ops.detach = boom
        with self.assertLogs(R.log, "ERROR") as cm:
            self.assertEqual(self.cleanup(), 1)
        self.assertTrue(any(self.dst() in l for l in cm.output), cm.output)
        self.assertEqual(len(os.listdir(self.holds)), 1, "the hold stays")
        self.assertTrue(os.path.exists(os.path.join(self.w.secret, "shim-state", self.TAG + ".json")), "so does the record of what to undo")
        self.assertEqual(self.login_state()["steam-owner-lock"]["state"], "locked")
        self.ops.detach = real

    def test_still_mounted_keeps_the_hold_even_when_umount_returned_success(self):
        self.apply()
        self.ops.detach = lambda fd: None               # reports success, the mount table still lists the path
        self.assertIn(self.dst(), self.ops.mounted)
        with self.assertLogs(R.log, "ERROR"):
            self.assertEqual(self.cleanup(), 1)
        self.assertEqual(len(os.listdir(self.holds)), 1)
        self.assertEqual(self.login_state()["steam-owner-lock"]["state"], "locked")

    def test_a_later_successful_cleanup_releases_the_hold(self):
        self.apply()
        real = self.ops.detach
        self.ops.detach = lambda fd: None
        with self.assertLogs(R.log, "ERROR"):
            self.cleanup()
        self.ops.detach = real                           # the busy file is closed; the next stop works
        self.assertEqual(self.cleanup(), 0)
        self.assertEqual(os.listdir(self.holds), [])
        self.assertNotIn(self.dst(), self.ops.mounted)
        self.assertFalse(os.path.exists(os.path.join(self.w.secret, "shim-state", self.TAG + ".json")))
        self.assertEqual(self.login_state()["steam-owner-lock"]["state"], "on")

    def test_the_next_start_retries_an_unfinished_cleanup_and_is_refused_while_it_fails(self):
        self.apply()
        real = self.ops.detach
        self.ops.detach = lambda fd: None
        with self.assertLogs(R.log, "ERROR"):
            self.cleanup()
        with self.assertLogs(R.log, "ERROR"):
            rc, res = self.apply()
        self.assertEqual((rc, res["reason"], res["shim"]), (1, "failed", "cleanup-retry"))
        self.assertEqual(len(os.listdir(self.holds)), 1)
        self.ops.detach = real
        rc, res = self.apply()                           # retried cleanup succeeds, then the new apply holds the lock again
        self.assertEqual(rc, 0, res)
        self.assertEqual(len(os.listdir(self.holds)), 1)
        self.assertEqual(self.login_state()["steam-owner-lock"]["state"], "locked")

    def test_the_mount_table_check_reads_mountinfo_not_a_return_code(self):
        mi = os.path.join(self.w.t, "mountinfo")
        open(mi, "w").write("36 28 0:30 / /home/a\\040b/Steam rw - ext4 /dev/x rw\n37 28 0:31 / /other rw - tmpfs t rw\n")
        self.assertTrue(R.mountinfo_has("/home/a b/Steam", mi))
        self.assertFalse(R.mountinfo_has("/home/a b/Steam2", mi))
        self.assertTrue(R.mountinfo_has("/x", os.path.join(self.w.t, "unreadable")), "an unreadable table counts as mounted")

    def test_a_failed_apply_does_not_leave_the_lock_behind(self):
        self.w.plan(self.TAG, ["steam-companion-profile"])
        ops = FakeOps()
        ops.attach = lambda *a: (_ for _ in ()).throw(OSError("boom"))
        rc, res = R.apply_root(self.TAG, self.w.secret, self.shims, self.w.mapping, ops, FakeProbe(), self.w.getpwuid, self.w.shared,
                               runtime_root=self.w.rt, plan_owner=ME)
        self.assertEqual(rc, 1, res)
        self.assertEqual(os.listdir(self.holds), [])

    def test_a_refused_apply_takes_no_lock(self):
        self.w.plan(self.TAG, ["steam-companion-profile"])
        rc, _ = R.apply_root(self.TAG, self.w.secret, self.shims, self.w.mapping, self.ops, FakeProbe(procs=[(self.w.owner_uid, STEAM_EXE)]),
                             self.w.getpwuid, self.w.shared, runtime_root=self.w.rt, plan_owner=ME)
        self.assertEqual(rc, 3)
        self.assertFalse(os.path.exists(self.holds) and os.listdir(self.holds))

    def test_the_lock_is_per_owner(self):
        self.apply()
        p = self.probe()
        self.assertTrue(p.holds("steam", self.w.owner_uid))
        self.assertEqual(p.holds("steam", 4242), [])
        self.assertEqual(p.holds("other", self.w.owner_uid), [])

    # -- a user cannot forge or hide it -------------------------------------------------------------------------------------------
    def test_a_record_the_user_wrote_does_not_count_and_an_untrusted_folder_is_ignored(self):
        os.makedirs(self.holds, mode=0o700)
        good = {"v": 1, "name": "steam", "owner_uid": self.w.owner_uid}
        name = "steam.%d.x.hold" % self.w.owner_uid
        path = os.path.join(self.holds, name)

        def write(doc, mode=0o600):
            with open(path, "w") as fh:
                json.dump(doc, fh)
            os.chmod(path, mode)

        write(good)
        self.assertEqual(len(self.probe().holds("steam", self.w.owner_uid)), 1, "control: a well-formed root-owned record counts")
        # not the trusted owner (stands for: written by the user)
        forged = S.Probe(holds_dir=self.holds, trusted_uid=ME + 1)
        self.assertEqual(forged.holds("steam", self.w.owner_uid), [])
        write(good, 0o644)                                                      # readable by others: not a root-only file
        self.assertEqual(self.probe().holds("steam", self.w.owner_uid), [])
        write(good, 0o606)
        self.assertEqual(self.probe().holds("steam", self.w.owner_uid), [])
        write(dict(good, owner_uid=4242))                                       # content names another owner
        self.assertEqual(self.probe().holds("steam", self.w.owner_uid), [])
        write(dict(good, name="other"))
        self.assertEqual(self.probe().holds("steam", self.w.owner_uid), [])
        with open(path, "w") as fh:
            fh.write("{not json")
        os.chmod(path, 0o600)
        self.assertEqual(self.probe().holds("steam", self.w.owner_uid), [])
        os.unlink(path)
        os.symlink(os.path.join(self.w.t, "elsewhere"), path)                    # a symlink is never followed
        open(os.path.join(self.w.t, "elsewhere"), "w").write(json.dumps(good)); os.chmod(os.path.join(self.w.t, "elsewhere"), 0o600)
        self.assertEqual(self.probe().holds("steam", self.w.owner_uid), [])
        os.unlink(path)
        write(good)
        os.chmod(self.holds, 0o755)                                              # a folder others can write to or list is not trusted
        self.assertEqual(self.probe().holds("steam", self.w.owner_uid), [])
        os.chmod(self.holds, 0o700)
        holds_link = os.path.join(self.w.t, "link")
        os.symlink(self.holds, holds_link)
        self.assertEqual(S.Probe(holds_dir=holds_link, trusted_uid=ME).holds("steam", self.w.owner_uid), [])
        self.assertEqual(S.Probe(holds_dir=os.path.join(self.w.t, "none"), trusted_uid=ME).holds("steam", self.w.owner_uid), [])

    def test_the_broker_side_defaults_trust_only_root_and_the_secret_folder(self):
        p = S.Probe()
        self.assertEqual((p.trusted_uid, p.holds_dir), (0, "/run/edy-rdp-selkies-secret/shim-holds"))

    # -- the process check sees the bootstrap -------------------------------------------------------------------------------------
    def test_a_companion_launch_is_refused_while_the_owners_steam_is_only_bootstrapping(self):
        sh = self.shims["steam-companion-profile"]
        ctx = self.w.ctx()
        self.w.owner_uid = ME                                  # fake /proc entries belong to the test's own uid
        ctx = self.w.ctx()
        self.assertIsNone(S.check_lock(sh, ctx, self.probe()))
        # steam.sh of the snap (the first thing a start runs; no ubuntu12_32/steam yet, /proc/<pid>/exe unreadable)
        self.fake_proc(100, ["/bin/bash", "/home/alice/snap/steam/common/.local/share/Steam/steam.sh"])
        self.assertEqual(S.check_lock(sh, ctx, self.probe()), sh["lock"]["message"])

    def test_the_bootstrap_is_seen_by_its_command_line_and_by_its_cgroup_alone(self):
        sh = self.shims["steam-companion-profile"]
        self.w.owner_uid = ME
        ctx = self.w.ctx()
        for i, (cmd, cg) in enumerate((
                (["/snap/steam/200/usr/lib/steam-runtime-tools/pv-adverb", "--x"], "0::/user.slice\n"),
                (["snap", "run", "steam"], "0::/user.slice\n"),
                (["/usr/bin/python3", "/opt/updater.py"], "0::/user.slice/user-1000.slice/user@1000.service/app.slice/snap.steam.steam-ab12.scope\n"))):
            d = tempfile.mkdtemp(dir=self.procs)
            self.fake_proc("%d" % (500 + i), cmd, cg)
            self.assertEqual(S.check_lock(sh, ctx, self.probe()), sh["lock"]["message"], cmd)
            subprocess.run(["rm", "-rf", os.path.join(self.procs, "%d" % (500 + i)), d])

    def test_unrelated_processes_and_other_accounts_do_not_lock_a_companion_launch(self):
        sh = self.shims["steam-companion-profile"]
        self.w.owner_uid = ME
        ctx = self.w.ctx()
        self.fake_proc(300, ["/usr/bin/firefox", "--new-window"], "0::/user.slice/app-firefox.scope\n")
        self.fake_proc(301, ["/bin/bash", "-c", "ls ~/snap/steam"], "0::/user.slice\n")      # only the first three words count
        self.assertIsNone(S.check_lock(sh, ctx, self.probe()))
        other = self.w.ctx()
        other.owner_uid, other.run_uid = 4242, 4243                       # a Steam of some third account is not ours to wait for
        self.fake_proc(302, ["snap", "run", "steam"])
        self.assertIsNone(S.check_lock(sh, other, self.probe()))

    def test_the_same_process_check_guards_the_sync_fallback(self):
        sh = self.shims["steam-companion-profile-sync"]
        self.w.owner_uid = ME
        self.fake_proc(400, ["/bin/bash", "/home/alice/snap/steam/common/.local/share/Steam/steam.sh"])
        self.assertEqual(S.check_lock(sh, self.w.ctx(), self.probe()), sh["lock"]["message"])

    # -- nothing else changes ----------------------------------------------------------------------------------------------------
    def test_non_steam_apps_and_the_companion_are_not_touched_by_a_held_lock(self):
        self.apply()
        ents = self.login_state(app={"exec": "gimp", "snap": None, "desktop_id": None, "profile_id": "gimp"})
        self.assertNotIn("steam-owner-lock", ents)
        self.assertNotIn("locked", [e["state"] for e in ents.values()])
        ents = {e["id"]: e for e in S.select(self.shims, self.w.ctx(runs_in="companion"), {}, self.probe())}
        self.assertNotIn("steam-owner-lock", ents, "the companion's own launch is not an owner launch")
        self.assertEqual(ents["steam-companion-profile"]["state"], "on", "its own hold does not lock itself")
        d = S.select(self.shims, self.w.ctx(session="desktop", runs_in="login"), {}, self.probe())
        self.assertNotIn("steam-owner-lock", [e["id"] for e in d])

    # -- schema -------------------------------------------------------------------------------------------------------------------
    def check(self, doc):
        return S.validate_shim(doc, schemas(), shipped=False)

    def test_the_schema_accepts_a_lock_only_shim_and_refuses_the_malformed_ones(self):
        base = {"id": "x-lock", "title": "t", "match": {"runs_in": ["login"]}, "lock": {"held_by": "steam", "message": "m"}}
        sh, why = self.check(base)
        self.assertIsNone(why); self.assertEqual(sh["steps"], [])
        for bad in (dict(base, lock={"message": "m"}),                                       # a lock that checks nothing
                    dict(base, lock={"held_by": "steam"}),                                   # no message
                    dict(base, lock={"held_by": "Bad Id", "message": "m"}),
                    dict(base, lock={"hold": "steam", "message": "m"}),                      # hold alone checks nothing
                    dict(base, lock={"process": {"uid": "either"}, "message": "m"}),         # a process without any glob
                    dict(base, lock={"process": {"uid": "either", "cgroup_globs": [""]}, "message": "m"}),
                    dict(base, lock={"process": {"uid": "everyone", "cgroup_globs": ["*"]}, "message": "m"}),
                    dict(base, lock={"held_by": "steam", "message": "m", "extra": 1}),
                    {k: v for k, v in base.items() if k != "lock"},                          # no steps and no lock
                    dict(base, steps=[])):
            self.assertIsNotNone(self.check(bad)[1], bad.get("lock"))
        ok = dict(base, lock={"hold": "steam", "process": {"uid": "owner", "cgroup_globs": ["*snap.steam.*"]}, "message": "m"})
        self.assertIsNone(self.check(ok)[1])

    @unittest.skipIf(jsonschema is None, "python3-jsonschema not installed")
    def test_jsonschema_and_the_in_repo_checker_agree_on_the_lock_fields(self):
        sch = schemas()
        v = jsonschema.Draft202012Validator(sch.doc)
        base = {"id": "x-lock", "title": "t", "lock": {"held_by": "steam", "message": "m"}}
        for doc, ok in ((base, True), (dict(base, lock={"held_by": "steam"}), False), (dict(base, steps=[]), False),
                        (dict(base, lock={"hold": "a", "message": "m", "process": {"uid": "owner", "cmdline_globs": ["x"]}}), True),
                        (dict(base, lock={"hold": "A b", "message": "m"}), False),
                        (dict(base, lock={"message": "m", "process": {"uid": "owner", "cgroup_globs": "x"}}), False)):
            self.assertEqual(not list(v.iter_errors(doc)), ok, doc)
            self.assertEqual(not A.check(sch.doc, doc, sch), ok, doc)


# ===================================================================================================================
class IdmapMount(unittest.TestCase):
    TAG = "1102-app-steam"

    def setUp(self):
        self.w = World(self)
        self.shims = shipped().shims
        self.src = os.path.join(self.w.owner_home, "snap/steam/common/.local/share/Steam")
        self.dst = os.path.join(self.w.run_home, "snap/steam/common/.local/share/Steam")
        os.makedirs(self.src)
        self.ops = FakeOps()

    def apply(self, tag=None, ids=("steam-companion-profile",), probe=None, **kw):
        tag = tag or self.TAG
        self.w.plan(tag, list(ids), **kw)
        return R.apply_root(tag, self.w.secret, self.shims, self.w.mapping, self.ops, probe or FakeProbe(), self.w.getpwuid, self.w.shared,
                            runtime_root=self.w.rt, plan_owner=ME)

    def cleanup(self, tag=None):
        return R.cleanup_root(tag or self.TAG, self.w.secret, self.shims, self.w.mapping, self.ops, self.w.getpwuid, self.w.shared, runtime_root=self.w.rt)

    def test_the_mount_is_built_from_directory_descriptors_in_the_race_free_order(self):
        rc, res = self.apply()
        self.assertEqual((rc, res["ok"]), (0, True), res)
        n = self.ops.names()
        # target folder (created), source folder, clone of the SOURCE tree, the user namespace, the idmap on the clone, attach to the TARGET
        self.assertEqual([x for x in n if x in ("clone_tree", "make_userns", "set_idmap", "attach")], ["clone_tree", "make_userns", "set_idmap", "attach"])
        self.assertEqual([c for c in self.ops.calls if c[0] == "make_userns"][0][1:], (self.w.owner_uid, self.w.run_uid, self.w.owner_uid, self.w.run_uid))
        self.assertEqual([c for c in self.ops.calls if c[0] == "clone_tree"][0][1], self.src)
        self.assertEqual([c for c in self.ops.calls if c[0] == "attach"][0][1:], (self.src, self.dst))
        self.assertIn(("open_dir", self.dst, True), self.ops.calls)                  # the target is created when missing, owned by the run-as account
        self.assertEqual(self.ops.mounted[self.dst][1], self.src)

    def test_the_mount_state_is_recorded_so_cleanup_undoes_exactly_that(self):
        self.apply()
        st = R.RootState.load(os.path.join(self.w.secret, "shim-state"), self.TAG)
        self.assertEqual([m["target"] for m in st.data["mounts"]], [self.dst])
        self.assertEqual(st.data["shims"], ["steam-companion-profile"])
        self.assertEqual(stat.S_IMODE(os.stat(st.path).st_mode), 0o600)
        self.assertEqual(self.cleanup(), 0)
        self.assertIn(("detach", self.dst), self.ops.calls)
        self.assertEqual(self.ops.mounted, {})
        self.assertFalse(os.path.exists(st.path))
        self.assertEqual(self.cleanup(), 0, "a second cleanup of nothing is a quiet success")

    def test_a_second_session_of_the_same_account_shares_the_mount_and_the_last_one_out_unmounts(self):
        self.apply("1102-app-steam")
        self.w.plan("1102-app-other", ["steam-companion-profile"], app_id="other")
        rc, res = R.apply_root("1102-app-other", self.w.secret, self.shims, self.w.mapping, self.ops, FakeProbe(), self.w.getpwuid, self.w.shared,
                               runtime_root=self.w.rt, plan_owner=ME)
        self.assertEqual(rc, 0, res)
        self.assertEqual(self.ops.names().count("attach"), 1, "the second tag reused the mount")
        self.cleanup("1102-app-steam")
        self.assertIn(self.dst, self.ops.mounted, "still in use by the other tag")
        self.cleanup("1102-app-other")
        self.assertNotIn(self.dst, self.ops.mounted)

    def test_a_mount_whose_id_changed_is_not_ours_and_is_left_alone(self):
        self.apply()
        self.ops.mounted[self.dst] = (999, "somebody-else")
        self.cleanup()
        self.assertNotIn(("detach", self.dst), self.ops.calls)

    def test_a_failure_in_a_later_step_rolls_back_what_was_mounted(self):
        orig = self.ops.attach

        def boom(tree, target):
            orig(tree, target)
            raise OSError(22, "invalid argument")
        self.ops.attach = boom
        rc, res = self.apply()
        self.assertEqual(rc, 1); self.assertEqual(res["reason"], "failed"); self.assertIn("idmap_mount", res["message"])

    def test_the_plan_is_checked_against_the_companion_mapping_and_the_tag(self):
        p = self.w.plan(self.TAG, ["steam-companion-profile"])
        with self.assertRaises(S.ShimError):
            R.apply_root(self.TAG, self.w.secret, self.shims, {}, self.ops, FakeProbe(), self.w.getpwuid, self.w.shared, runtime_root=self.w.rt, plan_owner=ME)
        with self.assertRaises(S.ShimError):                               # the tag says uid 1103, the plan says 1102
            os.rename(p, os.path.join(self.w.secret, "u1103-a-steam.shims.json"))
            R.apply_root("u1103-a-steam", self.w.secret, self.shims, {self.w.owner_uid: (1103, "x")}, self.ops, FakeProbe(), self.w.getpwuid,
                         self.w.shared, runtime_root=self.w.rt, plan_owner=ME)
        self.assertEqual(self.ops.calls, [])

    def test_a_loose_plan_file_is_refused(self):
        p = self.w.plan(self.TAG, ["steam-companion-profile"])
        os.chmod(p, 0o666)
        with self.assertRaises(S.ShimError):
            R.read_plan(p, ME)

    def test_a_shim_that_is_unavailable_here_is_reported_with_its_reason_and_nothing_is_mounted(self):
        for kw, word in (({"kernel": (5, 4)}, "kernel"), ({"fs": "btrfs"}, "btrfs"), ({"connected": False}, "not connected")):
            rc, res = self.apply(probe=FakeProbe(**kw))
            self.assertEqual(rc, 3, kw); self.assertEqual(res["reason"], "unavailable"); self.assertIn(word, res["message"])
        self.assertEqual(self.ops.calls, [])

    def test_the_unit_is_for_a_separate_account_only(self):
        self.w.plan("1102-app-steam", ["steam-companion-profile"])
        with self.assertRaises(S.ShimError):
            R.apply_root("1102-app-steam", self.w.secret, self.shims, {1102: (1102, "x")}, self.ops, FakeProbe(), self.w.getpwuid, self.w.shared,
                         runtime_root=self.w.rt, plan_owner=ME)

    def test_the_real_mount_module_uses_the_new_mount_api_and_refuses_a_symlink_component(self):
        import edy_rdp_mounts as M
        src = open(os.path.join(ROOT, "selkies", "edy_rdp_mounts.py")).read()
        for needle in ("SYS_OPEN_TREE", "SYS_MOVE_MOUNT", "SYS_MOUNT_SETATTR", "MOUNT_ATTR_IDMAP", "O_NOFOLLOW", "MNT_DETACH"):
            self.assertTrue(needle in src, needle)
        self.assertNotRegex(src, r"subprocess|os\.system|\"mount\"")
        os.symlink("/", os.path.join(self.w.run_home, "ln"))
        with self.assertRaises(OSError):
            M.open_dir_nofollow(self.w.run_home, ["ln"])


# ===================================================================================================================
class BrokerReadsWhatTheUnitWrites(unittest.TestCase):
    """1.18.2: the broker reported `shim-failed` although the unit had succeeded. Both ends are REAL here: the broker's `_shim_apply`
    runs, its `systemctl start` is answered by the real `cmd_root` of edy-rdp-selkies-shim (result-writing code included), only the
    kernel mount calls and the account database are stand-ins."""
    TAG = "1102-app-steam"

    def setUp(self):
        import importlib.util
        import edy_rdp_selkies_broker as B
        self.B = B
        self.w = World(self)
        os.makedirs(os.path.join(self.w.owner_home, "snap/steam/common/.local/share/Steam"))
        spec = importlib.util.spec_from_file_location("shimcli", os.path.join(ROOT, "selkies", "edy-rdp-selkies-shim.py"))
        self.cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.cli)
        self.cli.SECRET_DIR = self.w.secret
        cfg = B.Config(secret_dir=self.w.secret, secret_uid=ME)
        self.sd = B.Systemd(cfg)
        self.ops = FakeOps()
        self.calls = []
        self.rc = 0
        real_apply = R.apply_root
        shims = shipped().shims
        patches = [mock.patch.object(os, "geteuid", lambda: 0), mock.patch("edy_rdp_mounts.Mounts", lambda: self.ops),
                   mock.patch.object(self.cli.C, "read_mapping", lambda *a, **k: self.w.mapping),
                   mock.patch.object(self.cli, "load_all", lambda: (None, mock.Mock(shims=shims))),
                   mock.patch.object(self.cli.R, "apply_root", lambda tag, sd, sh, mp, ops: real_apply(
                       tag, sd, sh, mp, ops, FakeProbe(), self.w.getpwuid, self.w.shared, runtime_root=self.w.rt, plan_owner=ME))]
        for p in patches:
            p.start(); self.addCleanup(p.stop)

        def run(*argv, timeout=60, input=None):
            self.calls.append(argv)
            assert argv[:2] == ("systemctl", "start") and "--wait" not in argv, argv      # `--wait` never returns for RemainAfterExit
            rc = self.cli.cmd_root(["apply", self.TAG])
            return mock.Mock(returncode=rc or self.rc)
        self.sd._run = run
        self.spec = {"owner_uid": self.w.owner_uid, "app": {"exec": "steam", "snap": "steam", "desktop_id": None, "profile_id": "steam"},
                     "ids": ["steam-companion-profile"], "toggles": {}}

    def test_success_of_the_real_unit_is_success_of_the_broker(self):
        self.assertTrue(self.sd._shim_apply(self.w.run_uid, "steam", self.spec), self.sd.shim_failure)
        self.assertEqual(self.sd.shim_failure, {})
        res = json.load(open(os.path.join(self.w.secret, self.TAG + ".shims.result")))
        self.assertTrue(res["ok"]); self.assertIn("attach", self.ops.names())

    def test_a_refusal_of_the_real_unit_names_the_shim(self):
        self.spec["ids"] = ["steam-shared-library"]                       # off by default: the unit refuses it
        self.assertFalse(self.sd._shim_apply(self.w.run_uid, "steam", self.spec))
        why = self.sd.shim_failure[(self.w.run_uid, "steam")]
        self.assertEqual((why["reason"], why["shim"]), ("unavailable", "steam-shared-library"), why)

    def test_a_unit_that_left_no_result_is_a_failure_named_result_missing(self):
        with mock.patch.object(self.cli, "_write_result", lambda *a: None):
            self.assertFalse(self.sd._shim_apply(self.w.run_uid, "steam", self.spec))
        self.assertEqual(self.sd.shim_failure[(self.w.run_uid, "steam")]["shim"], "result-missing")

    def test_systemctl_failing_after_a_success_result_is_still_a_failure(self):
        self.rc = 1
        self.assertFalse(self.sd._shim_apply(self.w.run_uid, "steam", self.spec))
        self.assertEqual(self.sd.shim_failure[(self.w.run_uid, "steam")]["shim"], "unit-status")

    def test_a_result_file_a_user_could_have_written_is_not_believed(self):
        path = os.path.join(self.w.secret, self.TAG + ".shims.result")
        for mode in (0o666, 0o640):
            with open(path, "w") as fh:
                json.dump({"ok": True}, fh)
            os.chmod(path, mode)
            self.assertEqual(self.B._read_shim_result(path, ME)["shim"], "result-unreadable", oct(mode))


class SyncFallbackAndSharedLibrary(unittest.TestCase):
    def setUp(self):
        self.w = World(self)
        self.shims = shipped().shims
        self.srcdir = os.path.join(self.w.owner_home, "snap/steam/common/.local/share/Steam")
        self.dstdir = os.path.join(self.w.run_home, "snap/steam/common/.local/share/Steam")
        os.makedirs(os.path.join(self.srcdir, "config"))
        os.makedirs(os.path.join(self.srcdir, "userdata/7"))
        open(os.path.join(self.srcdir, "config/config.vdf"), "w").write("cfg")
        open(os.path.join(self.srcdir, "userdata/7/localconfig.vdf"), "w").write("lc")
        os.symlink("/etc/passwd", os.path.join(self.srcdir, "config/evil-link"))
        open(os.path.join(self.srcdir, "steamapps.vdf"), "w").write("not in paths")
        self.chown = mock.patch("os.chown").start()                # the test is not root; ownership is asserted on the calls instead
        self.addCleanup(mock.patch.stopall)

    def apply(self, probe):
        self.w.plan("1102-app-steam", ["steam-companion-profile-sync"])
        return R.apply_root("1102-app-steam", self.w.secret, self.shims, self.w.mapping, FakeOps(), probe, self.w.getpwuid, self.w.shared,
                            runtime_root=self.w.rt, plan_owner=ME)

    def test_the_fallback_applies_only_where_the_mount_does_not(self):
        on = {e["id"]: e["state"] for e in S.select(self.shims, self.w.ctx(), {}, FakeProbe(), with_lock=False)}
        self.assertEqual(on["steam-companion-profile"], "on"); self.assertEqual(on["steam-companion-profile-sync"], "unavailable")
        off = {e["id"]: e["state"] for e in S.select(self.shims, self.w.ctx(), {}, FakeProbe(fs="btrfs"), with_lock=False)}
        self.assertEqual(off["steam-companion-profile"], "unavailable"); self.assertEqual(off["steam-companion-profile-sync"], "on")

    def test_sync_copies_the_listed_paths_as_the_run_as_account_and_skips_symlinks(self):
        rc, res = self.apply(FakeProbe(fs="btrfs"))
        self.assertEqual(rc, 0, res)
        self.assertEqual(open(os.path.join(self.dstdir, "config/config.vdf")).read(), "cfg")
        self.assertEqual(open(os.path.join(self.dstdir, "userdata/7/localconfig.vdf")).read(), "lc")
        self.assertFalse(os.path.lexists(os.path.join(self.dstdir, "config/evil-link")), "a symlink in the tree is never copied or followed")
        self.assertFalse(os.path.exists(os.path.join(self.dstdir, "steamapps.vdf")), "only the listed paths")
        owners = {c.args[1:3] for c in self.chown.call_args_list}
        self.assertIn((self.w.run_uid, self.w.run_uid), owners)

    def test_sync_runs_under_the_lock_and_refuses_while_steam_runs(self):
        rc, res = self.apply(FakeProbe(fs="btrfs", procs=[(self.w.run_uid, STEAM_EXE)]))
        self.assertEqual((rc, res["reason"]), (3, "locked"))
        self.assertFalse(os.path.exists(self.dstdir))
        self.assertTrue(os.path.isdir(os.path.join(self.w.secret, "shim-locks")))

    def test_cleanup_copies_back_to_the_owner_owned_by_the_owner(self):
        self.apply(FakeProbe(fs="btrfs"))
        open(os.path.join(self.dstdir, "config/new-from-companion.vdf"), "w").write("new")
        self.chown.reset_mock()
        rc = R.cleanup_root("1102-app-steam", self.w.secret, self.shims, self.w.mapping, FakeOps(), self.w.getpwuid, self.w.shared, runtime_root=self.w.rt)
        self.assertEqual(rc, 0)
        self.assertEqual(open(os.path.join(self.srcdir, "config/new-from-companion.vdf")).read(), "new")
        self.assertIn((self.w.owner_uid, self.w.owner_uid), {c.args[1:3] for c in self.chown.call_args_list})

    def test_the_shared_library_is_opt_in_and_off_by_default(self):
        st = {e["id"]: e for e in S.select(self.shims, self.w.ctx(), {}, FakeProbe(), with_lock=False)}
        self.assertEqual(st["steam-shared-library"]["state"], "off"); self.assertFalse(st["steam-shared-library"]["enabled"])
        st = {e["id"]: e for e in S.select(self.shims, self.w.ctx(), {"steam-shared-library": True}, FakeProbe(), with_lock=False)}
        self.assertEqual(st["steam-shared-library"]["state"], "on")

    def test_the_library_step_registers_it_in_both_accounts_with_a_backup_and_keeps_game_data_alone(self):
        lib = os.path.join(self.w.shared, "alice", "SteamLibrary")
        os.makedirs(lib)
        games = os.path.join(lib, "steamapps", "common", "Game")
        os.makedirs(games)
        open(os.path.join(games, "data.bin"), "wb").write(b"\0" * 10)
        vdfs = []
        for home in (self.w.owner_home, self.w.run_home):
            d = os.path.join(home, "snap/steam/common/.local/share/Steam/steamapps")
            os.makedirs(d, exist_ok=True)
            p = os.path.join(d, "libraryfolders.vdf")
            with open(p, "w") as fh:
                fh.write(LIBRARYFOLDERS)
            vdfs.append(p)
        ctx = self.w.ctx()
        params = {"library": "/mnt/edy-rdp-shared/{owner}/SteamLibrary", "vdf": ["{owner_home}/snap/steam/common/.local/share/Steam/steamapps/libraryfolders.vdf",
                                                                              "{run_home}/snap/steam/common/.local/share/Steam/steamapps/libraryfolders.vdf"]}
        with mock.patch.object(S, "SHARED_ROOT", self.w.shared):
            ctx.shared_root = self.w.shared
            params["library"] = self.w.shared + "/{owner}/SteamLibrary"
            out = R.verb_steam_library(params, ctx)
            again = R.verb_steam_library(params, ctx)
        self.assertEqual([o[1] for o in out], ["registered", "registered"])
        self.assertEqual([o[1] for o in again], ["already registered", "already registered"])
        for p in vdfs:
            self.assertEqual(open(p + ".edy-rdp-backup").read(), LIBRARYFOLDERS, "the first backup is the original")
            self.assertIn(lib, V.library_paths(V.parse(open(p).read())))
        self.assertEqual(open(os.path.join(games, "data.bin"), "rb").read(), b"\0" * 10)

    def test_a_missing_or_malformed_libraryfolders_file_is_left_alone(self):
        d = os.path.join(self.w.owner_home, "snap/steam/common/.local/share/Steam/steamapps")
        os.makedirs(d)
        open(os.path.join(d, "libraryfolders.vdf"), "w").write('"libraryfolders"\n{\n\t"0" {\n')
        ctx = self.w.ctx(); ctx.shared_root = self.w.shared
        params = {"library": self.w.shared + "/{owner}/SteamLibrary", "vdf": ["{owner_home}/snap/steam/common/.local/share/Steam/steamapps/libraryfolders.vdf",
                                                                           "{run_home}/snap/steam/common/.local/share/Steam/steamapps/libraryfolders.vdf"]}
        out = R.verb_steam_library(params, ctx)
        self.assertIn("left alone", out[0][1]); self.assertIn("no folder yet", out[1][1])
        self.assertEqual(open(os.path.join(d, "libraryfolders.vdf")).read(), '"libraryfolders"\n{\n\t"0" {\n')
        self.assertFalse(os.path.exists(os.path.join(d, "libraryfolders.vdf.edy-rdp-backup")))


LIBRARYFOLDERS = ('"libraryfolders"\n{\n\t"0"\n\t{\n\t\t"path"\t\t"/home/alice/snap/steam/common/.local/share/Steam"\n\t\t"label"\t\t""\n'
                  '\t\t"contentid"\t\t"1234567890"\n\t\t"totalsize"\t\t"0"\n\t\t"apps"\n\t\t{\n\t\t\t"228980"\t\t"123456"\n\t\t}\n\t}\n}\n')


class Vdf(unittest.TestCase):
    def test_a_real_looking_file_round_trips_byte_for_byte(self):
        self.assertEqual(V.dumps(V.parse(LIBRARYFOLDERS)), LIBRARYFOLDERS)

    def test_odd_but_legal_input_round_trips_or_is_refused_never_mangled(self):
        samples = ['"a"\n{\n\t"k"\t\t"v with \\"quote\\" and \\\\ slash"\n}\n', '"a"\n{\n}\n', '// comment\n"a"\n{\n\t"k"\t\t"v"\n}\n',
                   '"a"\r\n{\r\n\t"k"\t\t"v"\r\n}\r\n']
        for s in samples:
            try:
                doc = V.parse(s)
            except V.VdfError:
                continue
            out = V.dumps(doc)
            self.assertEqual(V.parse(out), doc, s)

    def test_malformed_input_is_refused_not_guessed(self):
        for bad in ('"a"\n{\n\t"k"\t\t"v"\n', '"a" {', '"a"\n{\n"k"\n}\n', '}', '"a"\n{\n"b"\n{\n}\n}\n}\n', "\"unterminated\n"):
            with self.assertRaises(V.VdfError, msg=bad):
                V.parse(bad)

    def test_a_giant_or_deeply_nested_file_is_refused(self):
        with self.assertRaises(V.VdfError):
            V.parse('"a"\n{\n' + '"b"\n{\n' * 200 + "}\n" * 200 + "}\n")
        with self.assertRaises(V.VdfError):
            V.parse('"a" "' + "x" * (V.MAX_BYTES + 10) + '"')

    def test_add_library_adds_a_numbered_entry_once(self):
        doc = V.parse(LIBRARYFOLDERS)
        new, changed = V.add_library(doc, "/mnt/edy-rdp-shared/alice/SteamLibrary")
        self.assertTrue(changed)
        self.assertEqual(V.library_paths(new), ["/home/alice/snap/steam/common/.local/share/Steam", "/mnt/edy-rdp-shared/alice/SteamLibrary"])
        text = V.dumps(new)
        self.assertIn('\t"1"\n\t{\n\t\t"path"\t\t"/mnt/edy-rdp-shared/alice/SteamLibrary"', text)
        self.assertIn('"228980"\t\t"123456"', text, "the existing library and its apps are untouched")
        again, changed = V.add_library(V.parse(text), "/mnt/edy-rdp-shared/alice/SteamLibrary")
        self.assertFalse(changed); self.assertEqual(V.dumps(again), text)

    def test_a_library_path_with_a_quote_or_newline_is_refused(self):
        for bad in ('/a"b', "/a\nb", "relative", "/a\0b"):
            with self.assertRaises(V.VdfError, msg=bad):
                V.add_library(V.parse(LIBRARYFOLDERS), bad)


# ===================================================================================================================
class UserStagesAndDesktopEntries(unittest.TestCase):
    def setUp(self):
        self.w = World(self)
        self.t = tempfile.mkdtemp(prefix="edy-shims-user-")
        self.addCleanup(subprocess.run, ["rm", "-rf", self.t])

    def entries(self, session="desktop", runs_in="login"):
        c = self.w.ctx(session=session, runs_in=runs_in, app={"exec": "gimp", "snap": None, "desktop_id": None, "profile_id": "gimp"})
        c.runtime_dir = os.path.join(self.t, "rt"); os.makedirs(c.runtime_dir, exist_ok=True)
        return c, S.select(shipped().shims, c, {}, FakeProbe(), with_lock=False)

    def test_the_env_stage_gives_the_x11_environment_and_names_every_unset(self):
        c, ents = self.entries()
        env = {"GDK_DEBUG": "gl-disable", "WAYLAND_DISPLAY": "wayland-0", "XDG_DATA_DIRS": "/usr/share"}
        recs = R.run_env_stage(ents, c, env, "/usr/libexec/edy-rdp", config_home=os.path.join(self.t, "cfg"))
        got = {r[1]: r[2] for r in recs if r[0] == "set"}
        self.assertEqual(got["GDK_BACKEND"], "x11"); self.assertEqual(got["GDK_DEBUG"], "gl-disable,no-portals")
        self.assertEqual(got["WAYLAND_DISPLAY"], os.path.join(c.runtime_dir, "edy-rdp-selkies-no-wayland"))
        self.assertTrue(os.path.isfile(got["WAYLAND_DISPLAY"]), "the unconnectable stand-in exists")
        self.assertTrue(got["XDG_DATA_DIRS"].endswith(":/usr/share"))
        wire = R.format_records(recs)
        self.assertIn(b"GDK_BACKEND=x11\0", wire); self.assertTrue(wire.endswith(b"\0"))

    def test_the_logoff_launcher_is_pinned_and_the_overrides_are_rendered_per_session(self):
        c, ents = self.entries()
        cfg = os.path.join(self.t, "cfg")
        R.run_env_stage(ents, c, {}, "/usr/libexec/edy-rdp", config_home=cfg)
        self.assertIn("edy-rdp-selkies-logoff", open(os.path.join(cfg, "selkies-desktop", "config")).read())
        over = os.path.join(c.runtime_dir, "edy-rdp-selkies-overrides", "applications")
        self.assertEqual(sorted(os.listdir(over)), ["firefox_firefox.desktop", "org.gnome.Settings.desktop", "org.gnome.Shell.Extensions.desktop"])
        ff = open(os.path.join(over, "firefox_firefox.desktop")).read()
        self.assertIn("Exec=/usr/libexec/edy-rdp/edy-rdp-selkies-shim wrap firefox-selkies-profile %u", ff)
        self.assertNotIn("/snap/bin/firefox", ff)
        for n in ("org.gnome.Settings.desktop", "org.gnome.Shell.Extensions.desktop"):
            self.assertIn("NoDisplay=true", open(os.path.join(over, n)).read())

    def test_the_new_entries_equal_the_old_static_ones_apart_from_the_exec_path(self):
        c, ents = self.entries()
        R.run_env_stage(ents, c, {}, "@LIBEXEC@", config_home=os.path.join(self.t, "cfg"))
        over = os.path.join(c.runtime_dir, "edy-rdp-selkies-overrides", "applications")
        old = os.path.join(ROOT, "tests", "golden", "desktop-entries")

        def keys(path):
            d, sec = {}, None
            for line in open(path).read().splitlines():
                if line.startswith("["):
                    sec = line
                elif "=" in line:
                    k, v = line.split("=", 1)
                    d[(sec, k)] = v
            return d
        for n in ("firefox_firefox.desktop", "org.gnome.Settings.desktop", "org.gnome.Shell.Extensions.desktop"):
            a, b = keys(os.path.join(old, n)), keys(os.path.join(over, n))
            ex_a = {k: a.pop(k) for k in [k for k in a if k[1] == "Exec"]}
            ex_b = {k: b.pop(k) for k in [k for k in b if k[1] == "Exec"]}
            self.assertEqual(a, b, n)
            self.assertEqual(sorted(k[0] for k in ex_a), sorted(k[0] for k in ex_b), n)
            for k, va in ex_a.items():
                vb = ex_b[k]
                if n == "firefox_firefox.desktop":
                    self.assertEqual(va.replace("@LIBEXEC@/edy-rdp-selkies-firefox", "@LIBEXEC@/edy-rdp-selkies-shim wrap firefox-selkies-profile"), vb, (n, k))
                else:
                    self.assertEqual(va, vb, (n, k))

    def test_the_old_wrapper_and_the_shim_wrapper_make_the_same_calls(self):
        calls = {}
        for label, argv in (("old", ["bash", os.path.join(ROOT, "tests", "golden", "edy-rdp-selkies-firefox.sh.orig")]),
                            ("new", [sys.executable, os.path.join(ROOT, "selkies", "edy-rdp-selkies-shim.py"), "wrap", "firefox-selkies-profile"])):
            d = tempfile.mkdtemp(prefix="edy-shims-ff-"); self.addCleanup(subprocess.run, ["rm", "-rf", d])
            ini = os.path.join(d, ".mozilla/firefox/profiles.ini"); os.makedirs(os.path.dirname(ini))
            open(ini, "w").write("[Profile0]\nName=default\n")
            log = os.path.join(d, "log"); fake = os.path.join(d, "ff")
            open(fake, "w").write('#!/bin/sh\necho "$@" >> %s\n[ "$1" = -CreateProfile ] && printf "[Profile1]\\nName=$2\\n" >> %s\nexit 0\n' % (log, ini))
            os.chmod(fake, 0o755)
            env = dict(os.environ, EDY_RDP_SELKIES_FF_BIN=fake, EDY_RDP_SELKIES_FF_HOME=d, XDG_RUNTIME_DIR=d)
            for _ in range(2):
                subprocess.run(argv + ["https://x/"], env=env, check=True, timeout=30)
            calls[label] = open(log).read().splitlines()
        self.assertEqual(calls["old"], calls["new"])

    def test_the_cli_check_is_a_dry_run_that_names_the_mounts_and_the_reasons(self):
        cli = os.path.join(ROOT, "selkies", "edy-rdp-selkies-shim.py")
        r = subprocess.run([sys.executable, cli, "check", "--owner-uid", str(ME), "--run-uid", str(ME + 1), "--session", "app", "--exec", "steam",
                            "--snap", "steam"], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        ids = {s["id"]: s for s in out["shims"]}
        self.assertIn("steam-companion-profile", ids)
        self.assertIn(ids["steam-companion-profile"]["state"], ("on", "unavailable", "locked"))
        self.assertEqual([s["verb"] for s in ids["steam-companion-profile"]["steps"]], ["idmap_mount"])
        self.assertEqual(ids["steam-companion-profile"]["steps"][0]["class"], "root")
        r = subprocess.run([sys.executable, cli, "list", "--json"], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(s["id"] for s in json.loads(r.stdout)["shims"]), sorted(SHIPPED_IDS))

    def test_user_env_fails_closed_when_a_shipped_shim_does_not_load(self):
        cli = os.path.join(ROOT, "selkies", "edy-rdp-selkies-shim.py")
        bad = tempfile.mkdtemp(prefix="edy-shims-bad-"); self.addCleanup(subprocess.run, ["rm", "-rf", bad])
        for n in os.listdir(SHIPPED):
            open(os.path.join(bad, n), "w").write(open(os.path.join(SHIPPED, n)).read())
        open(os.path.join(bad, "x11-env.yaml"), "w").write("id: [broken")
        env = dict(os.environ, EDY_RDP_SHIMS_SHIPPED_DIR=bad)
        r = subprocess.run([sys.executable, cli, "user", "env", "desktop"], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertEqual(r.stdout, "")


# ===================================================================================================================
class GoldenModes(unittest.TestCase):
    """design 10.5: the converted code does what the 1.17.2 script did, per mode (env, argv, files, X11 helper calls)."""

    def test_the_four_modes_equal_the_captured_1_17_2_behaviour(self):
        import modes_harness as H
        want = json.load(open(os.path.join(ROOT, "tests", "golden", "modes.json")))
        got = H.capture(os.path.join(ROOT, "selkies"))
        self.assertEqual(sorted(got), sorted(want))
        for k in sorted(want):
            self.assertEqual(got[k], want[k], k)


# ===================================================================================================================
class PackagingAndSandbox(unittest.TestCase):
    def read(self, *p):
        return open(os.path.join(ROOT, *p)).read()

    def test_the_shim_unit_has_the_declared_shape_and_no_mount_namespace_directive(self):
        u = self.read("systemd", "edy-rdp-selkies-shim@.service.in")
        for need in ("Type=oneshot", "RemainAfterExit=yes", "root apply %i", "root cleanup %i", "NoNewPrivileges=yes", "CapabilityBoundingSet=",
                     "@LIBEXEC@/edy-rdp-selkies-shim"):
            self.assertIn(need, u)
        live = "\n".join(l for l in u.splitlines() if not l.lstrip().startswith("#"))
        for nope in ("ProtectSystem", "ProtectHome", "PrivateTmp", "PrivateMounts", "ProtectKernelTunables", "ProtectControlGroups",
                     "ProtectKernelModules", "ProtectKernelLogs", "ReadOnlyPaths", "InaccessiblePaths", "MountFlags", "PrivateDevices"):
            self.assertNotIn(nope, live, nope)     # each of them gives the unit a private mount namespace: its mounts would never reach the host
        caps = [l for l in live.splitlines() if l.startswith("CapabilityBoundingSet=")][0]
        self.assertNotIn("CAP_SYS_MODULE", caps); self.assertNotIn("CAP_NET", caps)

    def test_the_installer_places_everything_the_shim_system_needs(self):
        inst = self.read("install.sh")
        for need in ("selkies/edy-rdp-selkies-shim.py:edy-rdp-selkies-shim", "selkies/edy_rdp_shims.py:edy_rdp_shims.py", "selkies/edy_rdp_shim_run.py:edy_rdp_shim_run.py",
                     "selkies/edy_rdp_vdf.py:edy_rdp_vdf.py", "selkies/edy_rdp_mounts.py:edy_rdp_mounts.py", "edy-rdp-selkies-shim@.service", "PAYLOAD_DIRS=(shims)"):
            self.assertIn(need, inst)
        self.assertIn("PAYLOAD_DIRS", self.read("deploy.sh"))
        req = self.read("requires.txt")
        self.assertRegex(req, r"(?m)^python3-yaml\s+>=")
        lib = self.read("lib", "edy-rdp-requires.sh")
        for pm in ("dnf:python3-yaml", "pacman:python3-yaml", "zypper:python3-yaml", "import yaml"):
            self.assertIn(pm, lib)

    def test_the_broker_unit_sandbox_was_not_loosened_for_the_shims(self):
        u = self.read("systemd", "edy-rdp-selkies-broker.service.in")
        self.assertNotIn("shim", u.lower())
        for keep in ("NoNewPrivileges=yes", "ProtectSystem=strict"):
            self.assertIn(keep, u)
        try:
            base = subprocess.run(["git", "-C", ROOT, "show", "origin/main:systemd/edy-rdp-selkies-broker.service.in"], capture_output=True, text=True, timeout=30)
        except OSError:
            base = None
        if base is not None and base.returncode == 0:
            self.assertEqual(u, base.stdout)

    def test_the_broker_only_decides_it_never_mounts(self):
        src = self.read("selkies", "edy_rdp_selkies_broker.py")
        for nope in ("edy_rdp_mounts", "mount_setattr", "idmap", "os.chown(", "setfacl"):
            self.assertNotIn(nope, src.replace("# ", ""), nope)


if __name__ == "__main__":
    unittest.main()
