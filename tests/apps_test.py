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
        self.assertLess(a, src.index("subprocess.Popen(build_argv"))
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


if __name__ == "__main__":
    unittest.main()
