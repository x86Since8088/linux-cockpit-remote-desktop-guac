#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
"""The Applications page's server side (docs/APPS.md):
  * schema/app-profile.json and schema/apps-page.json are valid draft 2020-12 schemas (skipped without python3-jsonschema) and
    agree with each other (every editor field has a property, the order and the sections name the same fields);
  * selkies/edy_rdp_apps.py (the broker's validator) agrees with tests/app_profile_cases.json, which tests/js/apps_ui.test.js
    runs through the page's twin, and with the `jsonschema` package on the schema part of every case;
  * the environment deny list, the timers a profile asks for, the admin catalog loader;
  * the per-application launcher (selkies/edy-rdp-selkies-app-exec.py): the stored profile is checked again, the Firefox
    wrapper is chosen from the schema, the environment never carries a denied name.
"""
import importlib.util
import shutil
import time
import signal
import subprocess
import threading
import json
import os
import stat
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "selkies"))
import edy_rdp_apps as A  # noqa: E402

try:
    import jsonschema
    import referencing
    import referencing.jsonschema
except ImportError:
    jsonschema = None

SCHEMAS = A.Schemas(os.path.join(ROOT, "schema"))
CASES = json.load(open(os.path.join(ROOT, "tests", "app_profile_cases.json"), encoding="utf-8"))


def load_exec():
    spec = importlib.util.spec_from_file_location("app_exec", os.path.join(ROOT, "selkies", "edy-rdp-selkies-app-exec.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def schema_doc(name):
    return json.load(open(os.path.join(ROOT, "schema", name + ".json"), encoding="utf-8"))


class SchemaFiles(unittest.TestCase):
    def test_ids_and_markers(self):
        self.assertEqual(schema_doc("app-profile")["$id"], "edy-rdp:schema:app-profile")
        self.assertEqual(schema_doc("apps-page")["$id"], "edy-rdp:schema:apps-page")

    @unittest.skipUnless(jsonschema, "python3-jsonschema not installed")
    def test_are_2020_12_schemas(self):
        for n in ("app-profile", "apps-page"):
            d = schema_doc(n)
            self.assertEqual(d["$schema"], "https://json-schema.org/draft/2020-12/schema")
            jsonschema.Draft202012Validator.check_schema(d)

    def test_apps_page_fields_agree_with_the_profile_schema(self):
        page = schema_doc("apps-page")
        self.assertEqual(sorted(page["x-order"]), sorted(page["x-fields"]))
        self.assertEqual(sorted(page["x-order"]), sorted(page["properties"]))
        in_sections = [n for s in page["x-sections"] for n in s["fields"]]
        self.assertEqual(sorted(in_sections), sorted(page["x-fields"]), "every field is in exactly one section")
        ids = [f["id"] for f in page["x-fields"].values()]
        self.assertEqual(len(ids), len(set(ids)), "field ids are unique")
        prof = SCHEMAS.profile
        for n, f in page["x-fields"].items():
            if "path" not in f:
                continue
            node = prof
            for part in f["path"].split("."):
                node = (node.get("properties") or {}).get(part)
                self.assertIsNotNone(node, "%s: path %s is not a profile property" % (n, f["path"]))
        # the session fields are the Session window's own, by $ref
        for n in ("resolution", "scale", "audio", "clipboard", "open_in", "keep", "tdisc", "tinput", "tlife"):
            self.assertIn("edy-rdp:schema:session-types", json.dumps(prof["properties"]["session"]["properties"][n]), n)

    def test_open_in_defaults_pop_out_for_applications_and_this_page_for_desktops(self):
        prof = SCHEMAS.profile["properties"]["session"]["properties"]["open_in"]
        self.assertEqual(prof["default"], "popout")
        self.assertEqual(schema_doc("session-types")["properties"]["open_in"]["default"], "page")
        self.assertEqual(schema_doc("session-types")["properties"]["open_in"]["enum"], ["page", "popout"])

    def test_container_is_disabled_with_the_phase_a2_reason(self):
        page = schema_doc("apps-page")
        opt = page["x-fields"]["runs_in"]["base"]["options"]["container"]
        self.assertTrue(opt["disabled"])
        self.assertEqual(opt["reason"], "Containers arrive in phase A2")

    def test_every_wm_in_the_schema_is_a_known_one(self):
        self.assertEqual(tuple(SCHEMAS.profile["x-wms"]), A.WMS)
        self.assertEqual([w for w in SCHEMAS.profile["properties"]["wm"]["enum"] if w], list(A.WMS))
        for n in ("selkies", "openbox", "matchbox"):
            self.assertIn(n, schema_doc("apps-page")["x-fields"]["wm"]["base"]["options"])


class Validator(unittest.TestCase):
    def test_corpus(self):
        for c in CASES:
            with self.subTest(c["name"]):
                prof, why = A.validate_profile(c["doc"], SCHEMAS)
                self.assertEqual(prof is not None, c["valid"], why)

    @unittest.skipUnless(jsonschema, "python3-jsonschema not installed")
    def test_schema_part_agrees_with_jsonschema(self):
        reg = referencing.Registry()
        for name in ("app-profile", "session-types"):
            d = schema_doc(name)
            reg = reg.with_resource(d["$id"], referencing.Resource.from_contents(d, default_specification=referencing.jsonschema.DRAFT202012))
        v = jsonschema.Draft202012Validator(SCHEMAS.profile, registry=reg)
        for c in CASES:
            if "newline" in c["name"]:
                continue        # the `jsonschema` package lets Python's `$` match before a trailing newline; edy_rdp_apps is stricter on purpose
            with self.subTest(c["name"]):
                mine = A.check(SCHEMAS.profile, c["doc"], SCHEMAS) == []
                theirs = v.is_valid(c["doc"])
                self.assertEqual(mine, theirs)

    def test_too_large_and_not_json(self):
        big = {"id": "x", "name": "x", "runs_in": "login", "command": ["x"], "env": {"A": "x" * 40000}}
        self.assertEqual(A.validate_profile(big, SCHEMAS)[1], "too-large")
        self.assertEqual(A.validate_profile({"a": object()}, SCHEMAS)[1], "not-json")
        self.assertEqual(A.validate_profile("x", SCHEMAS)[1], "not-an-object")

    def test_env_denied(self):
        deny = SCHEMAS.profile["x-env-deny"]
        for n in ("DISPLAY", "HOME", "LD_PRELOAD", "SELKIES_X", "EDY_RDP_ANY", "XDG_SESSION_ID", "LD_AUDIT"):
            self.assertTrue(A.env_denied(n, deny), n)
        for n in ("LANG", "MOZ_FOO", "GTK_THEME", "TZ"):
            self.assertFalse(A.env_denied(n, deny), n)

    def test_pattern_dollar_does_not_match_before_a_newline(self):
        doc = dict(CASES[0]["doc"], id="abc\n")
        self.assertIsNone(A.validate_profile(doc, SCHEMAS)[0])

    def test_wm_names(self):
        self.assertEqual(A.normalise_wm("selkies-desktop"), "selkies")
        self.assertEqual(A.normalise_wm(""), "")
        self.assertIsNone(A.normalise_wm("i3"))

    def test_timers_a_profile_asks_for(self):
        self.assertEqual(A.profile_timers({"session": {"tdisc": "30", "tinput": "", "tlife": "480", "keep": True}}),
                         {"disconnected": 1800, "input": 0, "lifetime": 28800, "keep": True})
        self.assertEqual(A.profile_timers({}), {"disconnected": 0, "input": 0, "lifetime": 0, "keep": False})


class Catalog(unittest.TestCase):
    def write(self, d, name, doc, mode=0o644):
        p = os.path.join(d, name)
        with open(p, "w") as fh:
            json.dump(doc, fh)
        os.chmod(p, mode)
        return p

    def test_load_catalog_checks_ownership_mode_name_and_content(self):
        good = dict(CASES[0]["doc"], id="good")
        with tempfile.TemporaryDirectory() as d:
            self.write(d, "good.json", good)
            self.write(d, "mismatch.json", dict(good, id="other"))                    # file name must be the id
            self.write(d, "writable.json", dict(good, id="writable"), 0o666)          # group/other writable: ignored
            self.write(d, "badenv.json", dict(good, id="badenv", env={"HOME": "/x"}))
            self.write(d, "notes.txt", good)
            with open(os.path.join(d, "broken.json"), "w") as fh:
                fh.write("{")
            os.symlink(os.path.join(d, "good.json"), os.path.join(d, "link.json"))
            got = A.load_catalog(d, SCHEMAS, owner_uid=os.getuid())
            self.assertEqual(sorted(got), ["good"])
            self.assertEqual(A.load_catalog(d, SCHEMAS, owner_uid=os.getuid() + 1), {})   # not owned by the expected uid
            self.assertEqual(A.load_catalog(os.path.join(d, "missing"), SCHEMAS, owner_uid=os.getuid()), {})


class Launcher(unittest.TestCase):
    def setUp(self):
        self.x = load_exec()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = self.tmp.name
        self.prof = dict(CASES[0]["doc"], id="ff", env={"MOZ_FOO": "1"})

    def put(self, doc, uid=None, mode=0o600, name=None):
        uid = os.getuid() if uid is None else uid
        p = os.path.join(self.d, name or "%d-app-%s.json" % (uid, doc["id"]))
        with open(p, "w") as fh:
            json.dump(doc, fh)
        os.chmod(p, mode)
        return p

    def test_load_profile_checks_owner_mode_id_and_content(self):
        self.put(self.prof)
        got = self.x.load_profile("ff", SCHEMAS, self.d, owner_uid=os.getuid())
        self.assertEqual(got["command"][0], "/usr/bin/firefox")
        with self.assertRaises(ValueError):                                            # root-owned expected, file is ours
            self.x.load_profile("ff", SCHEMAS, self.d, owner_uid=os.getuid() + 1)
        self.put(self.prof, mode=0o666)
        with self.assertRaises(ValueError):
            self.x.load_profile("ff", SCHEMAS, self.d, owner_uid=os.getuid())
        self.put(dict(self.prof, env={"HOME": "/x"}))
        with self.assertRaises(ValueError):
            self.x.load_profile("ff", SCHEMAS, self.d, owner_uid=os.getuid())
        with self.assertRaises(ValueError):
            self.x.load_profile("../x", SCHEMAS, self.d, owner_uid=os.getuid())
        self.put(self.prof)
        os.replace(os.path.join(self.d, "%d-app-ff.json" % os.getuid()), os.path.join(self.d, "%d-app-gimp.json" % os.getuid()))
        with self.assertRaises(ValueError):                                            # the id inside must be the instance's
            self.x.load_profile("gimp", SCHEMAS, self.d, owner_uid=os.getuid())

    def test_load_profile_refuses_a_symlink(self):
        p = self.put(self.prof, name="real.json")
        os.symlink(p, os.path.join(self.d, "%d-app-ff.json" % os.getuid()))
        with self.assertRaises(OSError):
            self.x.load_profile("ff", SCHEMAS, self.d, owner_uid=os.getuid())

    def test_a_shims_wrapper_runs_the_program_through_the_shim_cli_when_it_exists(self):
        # the former edy-rdp-selkies-firefox wrapper is the `wrapper` step of the firefox-selkies-profile shim (docs/SHIMS.md)
        import edy_rdp_shim_run as SR
        lib = os.path.join(self.d, "libexec")
        os.mkdir(lib)
        plan = SR.LaunchPlan(); plan.wrapper_id = "firefox-selkies-profile"
        self.assertEqual(self.x.build_argv(self.prof, SCHEMAS, lib, plan), ["/usr/bin/firefox", "--new-window"], "no shim CLI installed: as given")
        w = os.path.join(lib, "edy-rdp-selkies-shim")
        with open(w, "w") as fh:
            fh.write("#!/bin/sh\n")
        os.chmod(w, 0o755)
        self.assertEqual(self.x.build_argv(self.prof, SCHEMAS, lib, plan), [w, "wrap", "firefox-selkies-profile", "--new-window"])
        self.assertEqual(self.x.build_argv(self.prof, SCHEMAS, lib), ["/usr/bin/firefox", "--new-window"], "no shim wrapper: as given")
        other = dict(self.prof, command=["/usr/bin/gimp", "a.png"])
        self.assertEqual(self.x.build_argv(other, SCHEMAS, lib, SR.LaunchPlan()), ["/usr/bin/gimp", "a.png"])

    def test_environment_is_the_session_plus_validated_variables(self):
        base = {"DISPLAY": ":7", "HOME": "/home/u", "LANG": "C"}
        env = self.x.build_env(dict(self.prof, env={"MOZ_FOO": "1", "LANG": "de_DE.UTF-8", "DISPLAY": ":0", "LD_PRELOAD": "/x"}), SCHEMAS, base)
        self.assertEqual(env["DISPLAY"], ":7", "a profile cannot point the application at another display")
        self.assertNotIn("LD_PRELOAD", env)
        self.assertEqual(env["MOZ_FOO"], "1")
        self.assertEqual(env["LANG"], "de_DE.UTF-8")
        self.assertEqual(env["EDY_RDP_SELKIES_APP"], "ff")
        self.assertEqual(base["LANG"], "C", "the caller's mapping is not changed")

    def test_the_x_cookie_is_copied_where_the_snap_profiles_allow_it(self):
        # the snap-xauth shim's `xauth` step, as the application launcher runs it (SR.run_launch_stage)
        import pwd
        import edy_rdp_shims as SH
        import edy_rdp_shim_run as SR
        shims = SH.load_shims(SH.ShimSchemas(os.path.join(ROOT, "schema")), os.path.join(ROOT, "shims"), None).shims
        with tempfile.TemporaryDirectory() as rt:
            prof = {"id": "gimp", "name": "G", "command": ["/usr/bin/gimp"], "runs_in": "login"}
            ctx = SH.Ctx.build(os.getuid(), os.getuid(), "app", "gimp", prof, pwd.getpwuid, os.path.dirname(rt))
            ctx.runtime_dir = rt
            entries = [e for e in SH.select(shims, ctx, {}, SH.Probe()) if e["id"] == "snap-xauth"]
            self.assertEqual(len(entries), 1)
            src = os.path.join(rt, "Xauthority")
            open(src, "w").write("COOKIE")
            env = {"XAUTHORITY": src, "XDG_RUNTIME_DIR": rt}
            plan = SR.run_launch_stage(entries, ctx, env)
            dst = os.path.join(rt, "xauth_edy-rdp-selkies-app-gimp")      # /run/user/<uid>/xauth_* is in the snap rules
            self.assertEqual(env["XAUTHORITY"], dst)
            self.assertEqual(open(dst).read(), "COOKIE")
            self.assertEqual(stat.S_IMODE(os.stat(dst).st_mode), 0o600)
            self.assertEqual(open(src).read(), "COOKIE", "the original stays")
            plan.cleanup()
            self.assertFalse(os.path.exists(dst), "the copy is removed when the application ends")
            for bad in ({"XAUTHORITY": os.path.join(rt, "none"), "XDG_RUNTIME_DIR": rt}, {"XDG_RUNTIME_DIR": rt}):
                e2 = dict(bad); SR.run_launch_stage(entries, ctx, e2)
                self.assertEqual(e2.get("XAUTHORITY"), bad.get("XAUTHORITY"), "no cookie to copy: nothing changes")

    def test_workdir_falls_back_to_home(self):
        self.assertEqual(self.x.workdir({"cwd": "/definitely/not/there"}), os.path.expanduser("~"))
        self.assertEqual(self.x.workdir({}), os.path.expanduser("~"))
        self.assertEqual(self.x.workdir({"cwd": self.d}), self.d)

    def test_window_manager_that_is_not_installed_is_not_started(self):
        self.assertEqual(self.x.start_wm("selkies", {}), (None, None))
        self.assertEqual(self.x.start_wm("nonsense", {}), (None, None))

    def test_main_refuses_a_bad_instance_name_without_stopping_anything(self):
        called = []
        self.x.stop_unit = lambda app: called.append(app)
        self.assertEqual(self.x.main(["x", "../evil"]), 3)
        self.assertEqual(called, [], "an id that is not an id never reaches a unit name")
        self.assertEqual(self.x.main(["x"]), 2)

    def test_activation_env_is_set_synchronously_before_the_window_manager_and_the_program(self):
        import inspect, time
        src = inspect.getsource(self.x.main)
        a = src.index("activate_portal_env(env, app)")
        self.assertLess(a, src.index("start_wm("))
        self.assertLess(a, src.index("supervise(run"))
        self.assertLess(src.index("shim_plan(app, prof, env)"), a)     # the snap-readable cookie copy (a shim) first
        # the launcher waits for the start script's phase: it has finished when the call returns
        fake = os.path.join(self.d, "fake-start"); mark = os.path.join(self.d, "done")
        open(fake, "w").write('#!/bin/sh\nsleep 0.5\necho "$@" > "%s"\n' % mark); os.chmod(fake, 0o755)
        os.environ["EDY_RDP_SELKIES_START"] = fake
        try:
            t = time.time(); self.assertTrue(self.x.activate_portal_env({"PATH": os.environ["PATH"]}, "gimp", uid=1234))
        finally:
            del os.environ["EDY_RDP_SELKIES_START"]
        self.assertGreaterEqual(time.time() - t, 0.5)
        self.assertEqual(open(mark).read().strip(), "x11-activate-app 1234 gimp")

    def test_activation_env_failure_is_a_warning_not_a_failed_start(self):
        fake = os.path.join(self.d, "bad-start"); open(fake, "w").write("#!/bin/sh\nexit 9\n"); os.chmod(fake, 0o755)
        os.environ["EDY_RDP_SELKIES_START"] = fake
        try:
            self.assertFalse(self.x.activate_portal_env({"PATH": os.environ["PATH"]}, "gimp"))
        finally:
            del os.environ["EDY_RDP_SELKIES_START"]



class LauncherControl(unittest.TestCase):
    """The launcher's part of the application bar: restart inside the session, normal exit, close, force quit, the log ring and its content."""

    def setUp(self):
        self.x = load_exec()
        self.d = tempfile.mkdtemp()
        self.ring = self.x.CT.LogRing(os.path.join(self.d, "ring.log"))
        self.run = self.x.AppRun(self.ring, x_close=lambda *a: (0, 0), grace=1, term_grace=1)
        self.marks = os.path.join(self.d, "marks")
        self.env = {"PATH": os.environ["PATH"]}

    def supervise(self, script):
        argv = ["/bin/sh", "-c", script]
        return self.x.supervise(self.run, self.ring, lambda: argv, self.env, self.d, {"command": argv})

    def wait_for(self, fn, secs=10):
        end = time.time() + secs
        while time.time() < end:
            if fn():
                return True
            time.sleep(0.05)
        return False

    def test_a_normal_exit_ends_the_session_and_keeps_the_exit_code(self):
        self.assertEqual(self.supervise("echo run >> %s; exit 3" % self.marks), 3)
        self.assertEqual(open(self.marks).read().split(), ["run"], "run once: the caller then stops the unit")

    def test_restart_runs_the_command_again_inside_the_same_session(self):
        script = "echo run >> %s; if [ $(wc -l < %s) -ge 2 ]; then exit 0; fi; sleep 60" % (self.marks, self.marks)
        out = {}
        t = threading.Thread(target=lambda: out.update(rc=self.supervise(script)))
        t.start()
        self.assertTrue(self.wait_for(lambda: os.path.exists(self.marks) and self.run.alive()))
        gen1 = self.run.gen
        self.assertTrue(self.run.restart()["ok"])
        t.join(15)
        self.assertFalse(t.is_alive(), "supervise returned: the second run exited normally")
        self.assertEqual(out["rc"], 0)
        self.assertEqual(open(self.marks).read().split(), ["run", "run"], "the command ran again")
        self.assertEqual(self.run.gen, gen1 + 1, "a new instance, the same launcher")
        self.assertIn("running it again", "\n".join(self.ring.tail(50)))

    def test_restart_is_rate_limited_and_refused_when_nothing_runs(self):
        self.assertEqual(self.run.restart()["error"], "not-running")
        self.run.child = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(lambda: (self.run.child.kill(), self.run.child.wait()))
        self.run.now = lambda: 100.0
        for _ in range(self.x.RESTARTS_PER_MINUTE):
            self.run.restarts.append(100.0)
        self.assertEqual(self.run.restart()["error"], "too-fast")

    def test_stop_signal_never_restarts(self):
        script = "echo run >> %s; sleep 60" % self.marks
        out = {}
        t = threading.Thread(target=lambda: out.update(rc=self.supervise(script)))
        t.start()
        self.assertTrue(self.wait_for(lambda: self.run.alive()))
        self.run.restart_wanted = True
        self.run.stop(signal.SIGTERM)                   # the unit is stopping
        t.join(15)
        self.assertFalse(t.is_alive())
        self.assertEqual(open(self.marks).read().split(), ["run"])

    def test_force_quit_kills_the_process_group_and_ends_the_session(self):
        script = "echo run >> %s; (sleep 60 &) ; sleep 60" % self.marks
        out = {}
        t = threading.Thread(target=lambda: out.update(rc=self.supervise(script)))
        t.start()
        self.assertTrue(self.wait_for(lambda: self.run.alive()))
        pgid = self.run.child.pid
        self.assertTrue(self.run.kill()["ok"])
        t.join(15)
        self.assertEqual(out["rc"], -signal.SIGKILL)
        self.assertEqual(open(self.marks).read().split(), ["run"], "force quit is not a restart")

    def test_close_asks_the_windows_first_then_falls_back_to_sigterm_after_the_grace_period(self):
        sent = []
        self.run.x_close = lambda *a: sent.append(1) or (2, 2)
        out = {}
        t = threading.Thread(target=lambda: out.update(rc=self.supervise("trap '' HUP; sleep 60")))
        t.start()
        self.assertTrue(self.wait_for(lambda: self.run.alive()))
        r = self.run.close()
        self.assertEqual((r["method"], r["windows"]), ("wm_delete", 2))
        self.assertTrue(self.run.alive(), "a polite close does not kill at once")
        t.join(15)                                      # grace=1: SIGTERM follows
        self.assertFalse(t.is_alive())
        self.assertEqual(out["rc"], -signal.SIGTERM)
        self.assertIn("did not close within", "\n".join(self.ring.tail(20)))

    def test_close_without_a_window_answer_sends_sigterm_at_once_with_a_clear_message(self):
        for found in (None, 0, 3):
            run = self.x.AppRun(self.ring, x_close=lambda *a, f=found: (f, 0) if f is not None else (None, None))
            run.child = subprocess.Popen(["sleep", "30"], start_new_session=True)
            run.gen = 1
            r = run.close()
            self.assertEqual(r["method"], "sigterm", found)
            self.assertIn("SIGTERM", r["message"])
            self.assertEqual(run.child.wait(5), -signal.SIGTERM)

    def test_the_log_ring_collects_the_programs_output_and_never_a_key(self):
        secret = "UPSTREAM-PASSWORD-123"
        env = {"PATH": os.environ["PATH"], "EDY_RDP_SELKIES_PASSWORD": secret, "SELKIES_BASIC_AUTH_PASSWORD": secret, "EDY_RDP_SELKIES_TOKEN": secret,
               "EDY_RDP_SELKIES_APP": "x", "LANG": "C"}
        clean = self.x.CT.scrub_env(env)
        self.assertEqual(sorted(clean), ["EDY_RDP_SELKIES_APP", "LANG", "PATH"], "key-like variables never reach the program")
        self.env = clean
        self.supervise("env; echo out; echo err >&2")
        text = "\n".join(self.ring.tail(500))
        self.assertIn("out", text); self.assertIn("err", text)
        self.assertNotIn(secret, text)
        self.assertNotIn(secret, open(self.ring.path).read())
        src = open(os.path.join(ROOT, "selkies", "edy-rdp-selkies-app-exec.py")).read()
        self.assertNotIn("%d.pw", src, "the launcher never reads the upstream password file")

    def test_the_control_socket_is_private_and_only_root_may_use_it(self):
        rt = tempfile.mkdtemp()
        path = self.x.CT.ctl_path(rt, "gimp")
        srv = self.x.CT.Server(path, self.x.make_handler(self.run, self.ring, self.d), self.x.CTL_ALLOWED_UIDS).start()
        self.addCleanup(srv.stop)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(self.x.CTL_ALLOWED_UIDS, (0,))
        if os.getuid() != 0:                            # we are "the application": the same uid as the launcher, not root
            self.assertEqual(self.x.CT.request(path, os.getuid(), {"cmd": "kill"}), {"ok": False, "error": "denied"})
            self.assertTrue(self.x.CT.CtlError and not self.run.alive(), "and nothing was killed")



class LifecycleWatcherTests(unittest.TestCase):
    """end_when (docs/SHIMS.md): last-window-closed / dbus-name-lost end the session after `grace` s; the default needs no watcher."""

    def setUp(self):
        self.x = load_exec()
        self.ring = self.x.CT.LogRing(None)
        self.run = self.x.AppRun(self.ring, x_close=lambda *a: (0, 0), grace=1, term_grace=1)
        self.ended = []
        self.run.alive = lambda gen=None: True
        self.run.end_for = lambda reason: (self.ended.append(reason), setattr(self.run, "end_reason", reason))
        self.t = [0.0]

    def watcher(self, lc, count=None, owner=None):
        full = {"end_when": "process-group-exit", "on_end": "close-popout", "grace": 3, "launch": {"args_append": [], "env": {}}}
        full.update(lc)
        return self.x.LifecycleWatcher(self.run, full, {}, count=count or (lambda env, why: 1), has_owner=owner or (lambda n, env: True), now=lambda: self.t[0])

    def test_default_has_no_watcher(self):
        self.assertFalse(self.watcher({}).active())

    def test_last_window_closed_waits_for_a_first_window_then_the_grace(self):
        n = [0]
        w = self.watcher({"end_when": "last-window-closed"}, count=lambda env, why: n[0])
        self.assertTrue(w.active())
        for _ in range(3):
            self.t[0] += 10; self.assertIsNone(w.tick())                # no window yet: a slow start never ends the session
        n[0] = 2; self.assertIsNone(w.tick())
        n[0] = 1; self.t[0] += 5; self.assertIsNone(w.tick())
        n[0] = 0; self.t[0] += 1; self.assertIsNone(w.tick())           # gone, grace starts
        n[0] = 1; self.t[0] += 2; self.assertIsNone(w.tick())           # a window came back (a dialog): the timer is reset
        n[0] = 0; self.t[0] += 1; self.assertIsNone(w.tick())
        self.t[0] += 2; self.assertIsNone(w.tick())
        self.t[0] += 1; self.assertEqual(w.tick(), "last-window-closed")
        self.assertEqual(self.ended, ["last-window-closed"]); self.assertIsNone(w.tick(), "declared once")

    def test_unknown_window_state_never_ends_the_session(self):
        w = self.watcher({"end_when": "last-window-closed"}, count=lambda env, why: (why.append("no display"), None)[1])
        for _ in range(5):
            self.t[0] += 10; self.assertIsNone(w.tick())
        self.assertEqual(self.ended, [])

    def test_dbus_name_lost(self):
        own = [True]
        w = self.watcher({"end_when": "dbus-name-lost", "dbus_name": "org.x.App", "grace": 0}, owner=lambda n, env: own[0] if n == "org.x.App" else None)
        self.assertIsNone(w.tick()); own[0] = False; self.assertEqual(w.tick(), "dbus-name-lost")

    def test_the_end_reason_file_and_the_unit_stop(self):
        with tempfile.TemporaryDirectory() as d:
            self.x.write_end_reason(d, "gimp", "last-window-closed", "keep-popout-with-message")
            p = self.x.CT.end_path(d, "gimp")
            self.assertEqual(open(p).read(), "last-window-closed keep"); self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)
            self.x.write_end_reason(d, "gimp", None, None)

    def test_end_for_stops_restarts_and_terminates_the_group(self):
        run = self.x.AppRun(self.ring, x_close=lambda *a: (0, 0), grace=1, term_grace=1)
        sent = []; run._signal_group = lambda sig, gen=None: sent.append(sig) or True
        run.restart_wanted = True; run.end_for("last-window-closed"); run.end_for("again")
        self.assertEqual(run.end_reason, "last-window-closed"); self.assertFalse(run.take_restart()); self.assertEqual(sent[:1], [self.x.signal.SIGTERM])


    def fake_broker(self, d, answer=True):
        import socket as sk, struct as st
        path = os.path.join(d, "b.sock"); got = []
        ls = sk.socket(sk.AF_UNIX); ls.bind(path); ls.listen(1)

        def serve():
            c, _ = ls.accept()
            n, = st.unpack(">I", c.recv(4)); c.recv(1)
            got.append((__import__("time").monotonic(), json.loads(c.recv(n - 1))))
            if answer:
                c.sendall(st.pack(">IB", 3, 0) + b"{}")
            c.close(); ls.close()
        threading.Thread(target=serve, daemon=True).start()
        return path, got

    def test_push_ended_sends_app_ended_and_waits_for_the_answer(self):
        with tempfile.TemporaryDirectory() as d:
            path, got = self.fake_broker(d)
            self.assertTrue(self.x.push_ended("gimp", "exited", True, sock_path=path))
            self.assertEqual(got[0][1], {"op": "app-ended", "app": "gimp", "reason": "exited", "keep": True})
            self.assertFalse(self.x.push_ended("gimp", "exited", sock_path=os.path.join(d, "none.sock")), "no broker: best effort, the sweep is the fallback")

    def test_the_lifecycle_end_pushes_before_the_sigterm_and_a_failing_push_changes_nothing(self):
        run = self.x.AppRun(self.ring, x_close=lambda *a: (0, 0), grace=1, term_grace=1)
        order = []; run._signal_group = lambda sig, gen=None: order.append("signal") or True
        run.on_end = lambda reason: order.append("push:" + reason)
        run.end_for("last-window-closed")
        self.assertEqual(order, ["push:last-window-closed", "signal"])
        run2 = self.x.AppRun(self.ring, x_close=lambda *a: (0, 0), grace=1, term_grace=1)
        run2._signal_group = lambda sig, gen=None: order.append("signal2") or True
        run2.on_end = lambda reason: 1 / 0
        run2.end_for("dbus-name-lost")
        self.assertEqual(order[-1], "signal2")


def xvfb():
    r, w = os.pipe()
    xv = subprocess.Popen(["Xvfb", "-displayfd", str(w), "-screen", "0", "640x480x24", "-nolisten", "tcp"], pass_fds=(w,), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    os.close(w)
    n = os.read(r, 16).decode().strip()
    env = dict(os.environ, DISPLAY=":" + n)
    env.pop("XAUTHORITY", None)
    return xv, env


class WindowTrackerOnXvfb(unittest.TestCase):
    """The X-event window tracker (design 9.10) against a real X server: opens, closes, titles, keys, the polite close of ONE window, focus,
    the control-channel verbs, and the lifecycle's last-window-closed fed by the tracker (first-window guard included)."""

    def setUp(self):
        try:
            import Xlib  # noqa: F401
        except ImportError:
            self.skipTest("python3-xlib is absent")
        if not shutil.which("Xvfb") or not shutil.which("xmessage"):
            self.skipTest("Xvfb / xmessage are absent")
        self.x = load_exec()
        self.xv, self.env = xvfb()
        self.addCleanup(lambda: (self.xv.terminate(), self.xv.wait()))
        self.apps = []
        self.addCleanup(lambda: [a.kill() for a in self.apps if a.poll() is None])
        self.logs = []
        self.changes = threading.Event()
        self.tr = self.x.WT.WindowTracker(self.x.open_display_for(self.env), log=self.logs.append, on_change=self.changes.set).start()
        self.addCleanup(self.tr.stop)
        self.assertTrue(self.tr.wait_ready(10)); self.assertTrue(self.tr.ok, self.tr.why)

    def app(self, title="hello"):
        a = subprocess.Popen(["xmessage", "-title", title, "text of " + title], env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.apps.append(a)
        return a

    def until(self, cond, secs=10):
        end = time.time() + secs
        while time.time() < end:
            if cond():
                return True
            self.changes.wait(0.2); self.changes.clear()
        return cond()

    def test_open_title_key_close_are_tracked_and_logged_without_polling(self):
        self.assertEqual(self.tr.count(), 0)
        a = self.app("First")
        self.assertTrue(self.until(lambda: self.tr.count() == 1))
        w = self.tr.list()[0]
        self.assertEqual((w["title"], w["type"], w["parent"]), ("First", "normal", None))
        self.assertRegex(w["key"], r"^w[0-9a-f]+-1$"); self.assertIn(w["pid"], (None, a.pid), "xmessage sets no _NET_WM_PID")
        self.assertTrue(any(l.startswith("window opened: key=%s" % w["key"]) and "title=First" in l for l in self.logs), self.logs)
        a.terminate(); a.wait(5)
        self.assertTrue(self.until(lambda: self.tr.count() == 0))
        self.assertTrue(any(l.startswith("window closed: key=%s" % w["key"]) for l in self.logs), self.logs)
        b = self.app("Second")
        self.assertTrue(self.until(lambda: self.tr.count() == 1))
        self.assertRegex(self.tr.list()[0]["key"], r"-2$", "a per-session counter: a reused window id is a NEW key")

    def test_focus_and_polite_close_of_one_window_by_key(self):
        a, b = self.app("A"), self.app("B")
        self.assertTrue(self.until(lambda: self.tr.count() == 2))
        ka = [w for w in self.tr.list() if w["title"] == "A"][0]["key"]
        run = self.x.AppRun(self.x.CT.LogRing(None), x_close=lambda *a: (0, 0))
        h = self.x.make_handler(run, self.x.CT.LogRing(None), "/tmp", tracker=self.tr, open_display=self.x.open_display_for(self.env))
        self.assertEqual([w["title"] for w in h({"cmd": "windows"})["windows"]], ["A", "B"])
        self.assertTrue(h({"cmd": "win-focus", "key": ka})["ok"])
        self.assertTrue(h({"cmd": "win-close", "key": ka})["ok"])
        self.assertEqual(a.wait(10), 0 if a.returncode == 0 else a.returncode)
        self.assertTrue(self.until(lambda: [w["title"] for w in self.tr.list()] == ["B"]))
        self.assertEqual(h({"cmd": "win-close", "key": ka})["error"], "gone", "a closed window's key is refused")
        self.assertEqual(h({"cmd": "win-close", "key": "../x"})["error"], "gone")
        self.assertIsNone(b.poll(), "the other window was not touched")

    def test_last_window_closed_uses_the_tracker_and_keeps_the_first_window_guard(self):
        run = self.x.AppRun(self.x.CT.LogRing(None), x_close=lambda *a: (0, 0))
        ended = []
        run.alive = lambda gen=None: True
        run.end_for = lambda r: ended.append(r)
        lc = {"end_when": "last-window-closed", "on_end": "close-popout", "grace": 1, "launch": {"args_append": [], "env": {}}}
        w = self.x.LifecycleWatcher(run, lc, self.env, count=lambda e, why: self.tr.count())
        self.tr.on_change = w.notify
        w.start()
        time.sleep(1.5)
        self.assertEqual(ended, [], "no window was ever seen: a slow starter never ends the session")
        a = self.app("Main")
        self.assertTrue(self.until(lambda: self.tr.count() == 1))
        time.sleep(1.2); self.assertEqual(ended, [])
        a.terminate(); a.wait(5)
        self.assertTrue(self.until(lambda: ended == ["last-window-closed"], 8), ended)


class XCloseUsesTheAppEnv(unittest.TestCase):
    """x_close_windows opens the display with the application's DISPLAY/XAUTHORITY, not the launcher's own os.environ."""

    def fake_xlib(self, seen, boom=None):
        import types
        disp = types.ModuleType("Xlib.display")

        class Display:
            def __init__(self, name=None):
                seen.append((name, os.environ.get("DISPLAY"), os.environ.get("XAUTHORITY")))
                if boom:
                    raise boom
                raise RuntimeError("stop after the connect")
        disp.Display = Display
        pkg = types.ModuleType("Xlib")
        pkg.X, pkg.Xatom, pkg.protocol, pkg.display = types.ModuleType("X"), types.ModuleType("Xatom"), types.ModuleType("protocol"), disp
        return {"Xlib": pkg, "Xlib.X": pkg.X, "Xlib.Xatom": pkg.Xatom, "Xlib.protocol": pkg.protocol, "Xlib.display": disp}

    def test_uses_app_env_and_restores_os_environ(self):
        from unittest import mock
        x, seen, why = load_exec(), [], []
        with mock.patch.dict(sys.modules, self.fake_xlib(seen)), mock.patch.dict(os.environ, {"DISPLAY": ":0", "XAUTHORITY": "/run/user/1005/Xauthority"}):
            r = x.x_close_windows({"DISPLAY": ":7", "XAUTHORITY": "/run/user/1005/app.xauth"}, why)
            self.assertEqual(os.environ["XAUTHORITY"], "/run/user/1005/Xauthority")
            self.assertEqual(os.environ["DISPLAY"], ":0")
        self.assertEqual(r, (None, None))
        self.assertEqual(seen, [(":7", ":7", "/run/user/1005/app.xauth")])
        self.assertIn("display refused", why[0])
        self.assertIn("RuntimeError", why[0])

    def test_close_passes_the_run_env_and_reports_the_reason(self):
        got = []
        x = load_exec()

        def xc(env, why):
            got.append(env)
            why.append("the display refused the connection (X: nope)")
            return None, None
        ring = x.CT.LogRing(None)
        run = x.AppRun(ring, x_close=xc, grace=1, term_grace=1, env={"DISPLAY": ":7"})
        r = run.close()
        self.assertEqual(got, [{"DISPLAY": ":7"}])
        self.assertIn("display refused", r["message"])
        self.assertNotIn("python3-xlib", r["message"])

    def test_missing_xlib_is_told_apart(self):
        from unittest import mock
        x, why = load_exec(), []
        with mock.patch.dict(sys.modules, {"Xlib": None}):
            self.assertEqual(x.x_close_windows({"DISPLAY": ":7"}, why), (None, None))
        self.assertIn("not installed", why[0])


class SessionCookieFile(unittest.TestCase):
    """Selkies' one shared Xauthority (a single wild entry) becomes a per-session file python-xlib matches."""

    def setUp(self):
        import edy_rdp_shim_run as SR
        self.SR = SR
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self.shared = os.path.join(self.d, "Xauthority")
        self.cookie = bytes(range(16))
        with open(self.shared, "wb") as f:
            f.write(SR.xauth_pack([(SR.XA_WILD, b"", b"", SR.XA_NAME, self.cookie)]))

    def ctx(self, session="app", app="txt"):
        return type("C", (), {"runtime_dir": self.d, "session": session, "app_id": app})()

    def test_local_entry_with_host_and_display_number_is_written_0600(self):
        SR = self.SR
        dst = SR.session_cookie_path(self.ctx())
        self.assertEqual(dst, os.path.join(self.d, "edy-rdp-selkies", "app-txt.xauth"))
        self.assertTrue(SR.write_session_cookie(self.shared, dst, ":7", hostname="h1"))
        self.assertEqual(stat.S_IMODE(os.stat(dst).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(dst)).st_mode), 0o700)
        ents = SR.xauth_read(dst)
        self.assertIn((SR.XA_LOCAL, b"h1", b"7", SR.XA_NAME, self.cookie), ents)
        self.assertIn((SR.XA_WILD, b"", b"", SR.XA_NAME, self.cookie), ents)
        self.assertFalse(SR.write_session_cookie(os.path.join(self.d, "none"), dst + "2", ":7"), "no cookie: nothing written")
        self.assertFalse(SR.write_session_cookie(self.shared, dst + "3", "nonsense"))

    def test_python_xlib_matches_the_session_file_but_not_the_shared_one(self):
        try:
            from Xlib import xauth
        except ImportError:
            self.skipTest("python3-xlib is absent")
        SR, host = self.SR, "h1"
        dst = SR.session_cookie_path(self.ctx())
        SR.write_session_cookie(self.shared, dst, ":7", hostname=host)
        mine = xauth.Xauthority(dst).get_best_auth(xauth.FamilyLocal, host.encode(), 7)
        self.assertEqual(mine, (b"MIT-MAGIC-COOKIE-1", self.cookie))
        with self.assertRaises(Exception):
            xauth.Xauthority(self.shared).get_best_auth(xauth.FamilyLocal, host.encode(), 7)

    def test_two_sessions_have_their_own_files_and_removal_is_per_session(self):
        SR = self.SR
        a, b = self.ctx("app", "txt"), self.ctx("app", "calc")
        d = self.ctx("desktop", None)
        for c, n in ((a, ":6"), (b, ":7"), (d, ":5")):
            self.assertTrue(SR.write_session_cookie(self.shared, SR.session_cookie_path(c), n))
        paths = {SR.session_cookie_path(c) for c in (a, b, d)}
        self.assertEqual(len(paths), 3)
        SR.remove_session_cookie(a)
        self.assertFalse(os.path.exists(SR.session_cookie_path(a)))
        self.assertTrue(os.path.exists(SR.session_cookie_path(b)))
        SR.remove_session_cookie(b); SR.remove_session_cookie(d)
        self.assertFalse(os.path.exists(os.path.join(self.d, "edy-rdp-selkies")), "the folder goes with the last file")
        self.assertTrue(os.path.exists(self.shared), "the shared file is never touched")

    def test_launch_stage_points_the_program_at_its_own_file(self):
        SR = self.SR
        env = {"XAUTHORITY": self.shared, "XDG_RUNTIME_DIR": self.d, "DISPLAY": ":6"}
        plan = SR.run_launch_stage([], self.ctx(), env)
        own = SR.session_cookie_path(self.ctx())
        self.assertEqual(env["XAUTHORITY"], own)
        self.assertTrue(os.path.isfile(own))
        plan.cleanup()
        self.assertFalse(os.path.exists(own), "removed when the application ends")

    @unittest.skipUnless(shutil.which("Xvfb") and shutil.which("xmessage"), "needs Xvfb and xmessage")
    def test_real_xvfb_with_the_shared_wild_cookie_closes_politely(self):
        try:
            import Xlib  # noqa: F401
        except ImportError:
            self.skipTest("python3-xlib is absent")
        SR, x = self.SR, load_exec()
        r, w = os.pipe()
        xv = subprocess.Popen(["Xvfb", "-displayfd", str(w), "-screen", "0", "640x480x24", "-nolisten", "tcp", "-auth", self.shared],
                              pass_fds=(w,), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        os.close(w)
        self.addCleanup(lambda: (xv.terminate(), xv.wait()))
        n = os.read(r, 16).decode().strip()
        own = SR.session_cookie_path(self.ctx())
        self.assertTrue(SR.write_session_cookie(self.shared, own, ":" + n))
        env = {"DISPLAY": ":" + n, "XAUTHORITY": own}
        app = subprocess.Popen(["xmessage", "hello"], env=dict(os.environ, **env), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: app.poll() is None and app.kill())
        found = sent = 0
        why = []
        end = time.time() + 10
        while time.time() < end and not sent:
            found, sent = x.x_close_windows(env, why)
            time.sleep(0.2)
        self.assertEqual((found, sent), (1, 1), why)
        self.assertIsNotNone(app.wait(10))


@unittest.skipUnless(shutil.which("Xvfb") and shutil.which("xmessage"), "needs Xvfb and xmessage")
class PoliteCloseOnXvfb(unittest.TestCase):
    """Close app, for real: a WM_DELETE_WINDOW ClientMessage over python-xlib closes an X client that handles it (no window manager,
    no host package beyond the python3-xlib prerequisite)."""

    def test_wm_delete_window_closes_the_application(self):
        try:
            import Xlib  # noqa: F401
        except ImportError:
            self.skipTest("python3-xlib is absent")
        x = load_exec()
        r, w = os.pipe()
        xv = subprocess.Popen(["Xvfb", "-displayfd", str(w), "-screen", "0", "640x480x24", "-nolisten", "tcp"], pass_fds=(w,),
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        os.close(w)
        self.addCleanup(lambda: (xv.terminate(), xv.wait()))
        n = os.read(r, 16).decode().strip()
        env = dict(os.environ, DISPLAY=":" + n)
        env.pop("XAUTHORITY", None)
        app = subprocess.Popen(["xmessage", "hello"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: app.poll() is None and app.kill())
        old = os.environ.get("DISPLAY"), os.environ.get("XAUTHORITY")
        os.environ["DISPLAY"] = env["DISPLAY"]; os.environ.pop("XAUTHORITY", None)
        try:
            found = sent = 0
            end = time.time() + 10
            while time.time() < end and not sent:                     # the window maps a moment after the process starts
                found, sent = x.x_close_windows({"DISPLAY": env["DISPLAY"]})
                time.sleep(0.2)
            self.assertEqual((found, sent), (1, 1))
        finally:
            for k, v in zip(("DISPLAY", "XAUTHORITY"), old):
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.assertEqual(app.wait(10), 0 if app.returncode == 0 else app.returncode, "the application closed itself")
        self.assertIsNotNone(app.returncode)


if __name__ == "__main__":
    unittest.main()
