#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
"""scripts/upstream-patches (docs/UPSTREAM-PATCHES.md): the upstream registry, the patch records, check / rebase / status, the
refresh tool's patch gate and the tool's provenance (it is a BORROWED copy of the ai-orchestrator pattern file).

Everything runs on a throwaway fixture project built in a temp directory (a mirror tree with a manifest, an external-source tree, a
runtime adapter with a marker, a source diff, behaviour probes), so every class of drift and every rebase class is exercised without
Selkies or the network. The last class runs the tool on THIS repository's real registry."""
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL = os.path.join(ROOT, "scripts", "upstream-patches")
REFRESH = os.path.join(ROOT, "selkies", "edy-rdp-selkies-client-refresh.py")
SCHEMAS = os.path.join(ROOT, "schema")


def sha(b):
    return hashlib.sha256(b if isinstance(b, bytes) else b.encode()).hexdigest()


A_JS = "export const hello = 1;\nconst port = new WebSocket(`/api/websockets`);\nfunction overlayInput() {}\n"
B_CSS = "@font-face { font-family: Inter; src: url(x.woff2) }\nbody { margin: 0 }\n"
C_TXT = "plain unpatched file\n"
D_C = "".join("line %d\n" % i for i in range(1, 41))
D_C_PATCHED = D_C.replace("line 20\n", "line 20\nline 20b ours\n")
IMPL = "// upstream-patch: fixture/0001\nfunction adapt() {}\n"


def make_diff(old, new, name):
    d = tempfile.mkdtemp()
    try:
        open(os.path.join(d, "old"), "w").write(old)
        open(os.path.join(d, "new"), "w").write(new)
        r = subprocess.run(["diff", "-u", "--label", "a/" + name, "--label", "b/" + name, "old", "new"], cwd=d, capture_output=True, text=True)
        return r.stdout
    finally:
        shutil.rmtree(d)


class Fixture:
    """A throwaway project: <root>/upstream/fixture, <root>/mirror (the pinned tree), <root>/ours/impl.js."""

    def __init__(self):
        self.root = tempfile.mkdtemp(prefix="uptest-")
        r = self.root
        os.makedirs(r + "/schema")
        for n in ("upstream.json", "upstream-patch.json"):
            shutil.copy(os.path.join(SCHEMAS, n), r + "/schema/" + n)
        os.makedirs(r + "/mirror/assets")
        self.w("mirror/a.js", A_JS)
        self.w("mirror/assets/b-AAAA.css", B_CSS)
        self.w("mirror/c.txt", C_TXT)
        self.w("mirror/index.html", "OURS derived")
        self.w("mirror/VERSION", "1.0.0\n")
        self.w("ours/impl.js", IMPL)
        self.w("pin.txt", "VERSION=1.0.0\n")
        self.write_manifest()
        self.w("src-old/src/d.c", D_C)
        self.w("upstream/fixture/patches/0003-diffpatch.patch", make_diff(D_C, D_C_PATCHED, "src/d.c"))
        self.w("upstream/fixture/upstream.yaml", textwrap.dedent("""\
            # edy-rdp:schema upstream
            name: fixture
            version: "1.0.0"
            artifacts:
              - {name: f.tgz, sha256: %s}
            trees:
              - {id: web, kind: mirror, root: mirror, manifest: mirror/files.json, exclude: [index.html, files.json, VERSION]}
              - {id: src, kind: external-source, root: null}
              - {id: bin, kind: package, root: null}
            pins:
              - {file: pin.txt, regex: '^VERSION=(\\S+)$', artifacts: false}
            marker_scan: ["ours/*.js"]
            """ % ("a" * 64)))
        self.w("upstream/fixture/patches/0001-adapter.yaml", textwrap.dedent("""\
            # edy-rdp:schema upstream-patch
            id: "0001"
            slug: adapter
            title: An adapter
            why: because
            kind: runtime-adapter
            tree: web
            implementation: {file: ours/impl.js, symbols: [adapt]}
            targets:
              - file: a.js
                upstream_sha256: %s
              - glob: "assets/*.css"
            anchors:
              - {file: a.js, literal: "/api/websockets"}
              - {file: a.js, regex: 'function\\s+overlayInput'}
              - {file: "assets/*.css", regex: '@font-face\\s*\\{'}
            """ % sha(A_JS)))
        self.w("upstream/fixture/patches/0002-probe.yaml", textwrap.dedent("""\
            # edy-rdp:schema upstream-patch
            id: "0002"
            slug: probe
            title: A behaviour
            why: because
            kind: behaviour-dependency
            tree: bin
            probes:
              - kind: command
                argv: ["{binary}", "-c", "print('flag --alpha and --beta')"]
                contains_all: ["--alpha", "--beta"]
              - kind: manual
                instruction: look at it
            """))
        self.w("upstream/fixture/patches/0003-diffpatch.yaml", textwrap.dedent("""\
            # edy-rdp:schema upstream-patch
            id: "0003"
            slug: diffpatch
            title: A source diff
            why: because
            kind: source-diff
            tree: src
            diff: 0003-diffpatch.patch
            strip: 1
            targets:
              - file: src/d.c
                upstream_sha256: %s
            """ % sha(D_C)))

    def w(self, rel, text):
        p = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "w" if isinstance(text, str) else "wb").write(text)

    def r(self, rel):
        return open(os.path.join(self.root, rel)).read()

    def write_manifest(self):
        files = {}
        for d, _, ns in os.walk(self.root + "/mirror"):
            for n in ns:
                rel = os.path.relpath(os.path.join(d, n), self.root + "/mirror")
                if rel not in ("index.html", "files.json", "VERSION"):
                    files[rel] = sha(open(os.path.join(d, n), "rb").read())
        self.w("mirror/files.json", json.dumps({"sha256": files}))

    def new_tree(self, **over):
        """A directory of 'new upstream files' (default = identical to the mirror); OVER maps path -> text or None (= remove)."""
        d = tempfile.mkdtemp(prefix="upnew-")
        shutil.copytree(self.root + "/mirror", d, dirs_exist_ok=True)
        for n in ("index.html", "files.json", "VERSION"):
            if os.path.exists(os.path.join(d, n)):
                os.remove(os.path.join(d, n))
        for k, v in over.items():
            p = os.path.join(d, k)
            if v is None:
                os.remove(p)
            else:
                os.makedirs(os.path.dirname(p), exist_ok=True)
                open(p, "w").write(v)
        return d

    def run(self, *args):
        r = subprocess.run([sys.executable, "-I", TOOL, "--root", self.root] + list(args), capture_output=True, text=True)
        return r.returncode, r.stdout + r.stderr

    def check(self, *extra):
        return self.run("check", "--tree-dir", "src=" + self.root + "/src-old", "--binary", sys.executable, *extra)

    def cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)


class Base(unittest.TestCase):
    def setUp(self):
        self.f = Fixture()
        self.addCleanup(self.f.cleanup)


class CheckTests(Base):
    def test_clean(self):
        rc, out = self.f.check()
        self.assertEqual(rc, 0, out)
        self.assertIn("RESULT: OK", out)

    def test_status_never_fails_and_lists_every_patch(self):
        self.f.w("mirror/c.txt", "tampered\n")
        rc, out = self.f.run("status")
        self.assertEqual(rc, 0, out)
        for ref in ("fixture/0001", "fixture/0002", "fixture/0003"):
            self.assertIn(ref, out)

    def test_mirror_modified_is_drift(self):
        self.f.w("mirror/c.txt", "tampered\n")
        rc, out = self.f.check()
        self.assertEqual(rc, 1)
        self.assertIn("MODIFIED", out)

    def test_mirror_extra_and_missing_files(self):
        self.f.w("mirror/extra.txt", "x")
        os.remove(self.f.root + "/mirror/c.txt")
        rc, out = self.f.check()
        self.assertEqual(rc, 1)
        self.assertIn("extra.txt is not in the manifest", out)
        self.assertIn("c.txt is in the manifest but missing", out)

    def test_target_hash_mismatch(self):
        p = "upstream/fixture/patches/0001-adapter.yaml"
        self.f.w(p, self.f.r(p).replace(sha(A_JS), "b" * 64))
        rc, out = self.f.check()
        self.assertEqual(rc, 1)
        self.assertIn("recorded bbbbbbbbbbbb", out)

    def test_anchor_missing(self):
        new = A_JS.replace("overlayInput", "renamedInput")
        self.f.w("mirror/a.js", new)
        self.f.write_manifest()
        p = "upstream/fixture/patches/0001-adapter.yaml"
        self.f.w(p, self.f.r(p).replace(sha(A_JS), sha(new)))
        rc, out = self.f.check()
        self.assertEqual(rc, 1)
        self.assertIn("anchor missing", out)
        self.assertIn("overlayInput", out)

    def test_anchor_min_count(self):
        p = "upstream/fixture/patches/0001-adapter.yaml"
        self.f.w(p, self.f.r(p).replace('literal: "/api/websockets"}', 'literal: "/api/websockets", min: 2}'))
        rc, out = self.f.check()
        self.assertEqual(rc, 1)
        self.assertIn("found 1 (need >= 2)", out)

    def test_glob_target_with_no_match(self):
        os.remove(self.f.root + "/mirror/assets/b-AAAA.css")
        self.f.write_manifest()
        rc, out = self.f.check()
        self.assertEqual(rc, 1)
        self.assertIn("matches no file", out)

    def test_marker_missing_in_implementation(self):
        self.f.w("ours/impl.js", "function adapt() {}\n")
        rc, out = self.f.check()
        self.assertEqual(rc, 1)
        self.assertIn("no `upstream-patch: fixture/0001` marker", out)

    def test_symbol_missing(self):
        self.f.w("ours/impl.js", IMPL.replace("adapt", "other"))
        rc, out = self.f.check()
        self.assertEqual(rc, 1)
        self.assertIn("symbol 'adapt'", out)

    def test_orphan_marker_resolves_to_no_record(self):
        self.f.w("ours/impl.js", IMPL + "// upstream-patch: fixture/0009\n")
        rc, out = self.f.check()
        self.assertEqual(rc, 1)
        self.assertIn("fixture/0009 at ours/impl.js:3 resolves to no record", out)

    def test_marker_for_an_unknown_upstream(self):
        self.f.w("ours/impl.js", IMPL + "// upstream-patch: nope/0001\n")
        rc, out = self.f.check()
        self.assertEqual(rc, 1)
        self.assertIn("nope/0001", out)

    def test_marker_lists(self):
        self.f.w("ours/impl.js", IMPL + "# upstream-patch: fixture/0001, fixture/0002\n")
        rc, out = self.f.check()
        self.assertEqual(rc, 0, out)

    def test_diff_that_no_longer_applies(self):
        self.f.w("src-old/src/d.c", D_C.replace("line 19\nline 20\n", "line 19\nCHANGED\n"))
        rc, out = self.f.check()
        self.assertEqual(rc, 1)
        self.assertIn("diff does not apply", out)

    def test_diff_touching_other_files_than_its_targets(self):
        p = "upstream/fixture/patches/0003-diffpatch.yaml"
        self.f.w(p, self.f.r(p).replace("src/d.c", "src/other.c"))
        rc, out = self.f.check()
        self.assertEqual(rc, 1)
        self.assertIn("the diff touches", out)

    def test_external_tree_absent_is_unchecked_not_drift(self):
        rc, out = self.f.run("check", "--binary", sys.executable)
        self.assertEqual(rc, 0, out)
        self.assertIn("is not present here", out)
        rc, out = self.f.run("check", "--binary", sys.executable, "--strict")
        self.assertEqual(rc, 1)

    def test_probe_fails(self):
        p = "upstream/fixture/patches/0002-probe.yaml"
        self.f.w(p, self.f.r(p).replace('"--beta"]', '"--gamma"]'))
        rc, out = self.f.check()
        self.assertEqual(rc, 1)
        self.assertIn("lacks '--gamma'", out)

    def test_probe_skipped_without_binary(self):
        rc, out = self.f.run("check", "--tree-dir", "src=" + self.f.root + "/src-old")
        self.assertEqual(rc, 0, out)
        self.assertIn("no binary to probe", out)

    def test_pin_disagreement(self):
        self.f.w("pin.txt", "VERSION=2.0.0\n")
        rc, out = self.f.check()
        self.assertEqual(rc, 1)
        self.assertIn("says 2.0.0 but upstream.yaml says 1.0.0", out)

    def test_pin_artifact_hash_required(self):
        p = "upstream/fixture/upstream.yaml"
        self.f.w(p, self.f.r(p).replace("artifacts: false", "artifacts: true"))
        rc, out = self.f.check()
        self.assertEqual(rc, 1)
        self.assertIn("lacks the sha256 of f.tgz", out)

    def test_schema_violation(self):
        p = "upstream/fixture/patches/0001-adapter.yaml"
        self.f.w(p, self.f.r(p).replace("kind: runtime-adapter", "kind: wishful"))
        rc, out = self.f.check()
        self.assertEqual(rc, 1)
        self.assertIn("[config]", out)

    def test_runtime_adapter_needs_anchors_per_schema(self):
        p = "upstream/fixture/patches/0001-adapter.yaml"
        t = self.f.r(p)
        self.f.w(p, t[:t.index("anchors:")])
        rc, out = self.f.check()
        self.assertEqual(rc, 1)
        self.assertIn("anchors", out)

    def test_file_name_must_match_id_and_slug(self):
        shutil.move(self.f.root + "/upstream/fixture/patches/0002-probe.yaml", self.f.root + "/upstream/fixture/patches/0002-other.yaml")
        rc, out = self.f.check()
        self.assertEqual(rc, 1)
        self.assertIn("do not match the file name", out)

    def test_superseded_records_are_not_enforced(self):
        p = "upstream/fixture/patches/0003-diffpatch.yaml"
        self.f.w("src-old/src/d.c", "totally different\n")
        self.f.w(p, self.f.r(p).replace("kind: source-diff", "kind: source-diff\nstatus: superseded"))
        rc, out = self.f.check()
        self.assertEqual(rc, 0, out)

    def test_json_output(self):
        rc, out = self.f.check("--json")
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(out)["ok"])

    def test_unknown_upstream_is_a_usage_error(self):
        rc, out = self.f.run("check", "--upstream", "nope")
        self.assertEqual(rc, 2)


class RebaseTests(Base):
    def rebase(self, new, *extra):
        return self.f.run("rebase", "--upstream", "fixture", "--tree", "web", "--new", new, "--binary", sys.executable,
                          "--report-dir", self.f.root + "/rep", *extra)

    def result(self, ref):
        rep = json.load(open(self.f.root + "/rep/rebase-report.json"))
        return {p["ref"]: p for p in rep["patches"]}[ref]["result"], rep

    def test_identical_tree_carries_everything(self):
        rc, out = self.rebase(self.f.new_tree())
        self.assertEqual(rc, 0, out)
        res, rep = self.result("fixture/0001")
        self.assertEqual(res, "carries")
        self.assertEqual(rep["files"]["counts"], {"unchanged": 3, "changed": 0, "added": 0, "removed": 0})
        self.assertTrue(os.path.isfile(self.f.root + "/rep/rebase-report.md"))

    def test_classes_unchanged_changed_patched_unpatched_added_removed(self):
        new = self.f.new_tree(**{"a.js": A_JS + "// new upstream line\n", "c.txt": "changed, nobody patches it\n", "added.txt": "new\n",
                                 "assets/b-AAAA.css": None, "assets/b-BBBB.css": B_CSS + "p{}\n"})
        rc, out = self.rebase(new)
        self.assertEqual(rc, 0, out)
        res, rep = self.result("fixture/0001")
        self.assertEqual(res, "applies")
        f = rep["files"]
        self.assertEqual([x["file"] for x in f["changed_patched"]], ["a.js"])
        self.assertEqual(f["changed_unpatched"], ["c.txt"])
        self.assertEqual([x["file"] for x in f["added"]], ["added.txt", "assets/b-BBBB.css"])
        self.assertEqual([x["file"] for x in f["removed"]], ["assets/b-AAAA.css"])
        self.assertEqual(f["removed"][0]["patches"], ["fixture/0001"], "the removed file was a (glob) dependency of 0001")
        md = open(self.f.root + "/rep/rebase-report.md").read()
        self.assertIn("Changed AND patched", md)
        self.assertIn("`c.txt`", md)

    def test_renamed_hashed_bundle_still_matches_the_glob(self):
        new = self.f.new_tree(**{"assets/b-AAAA.css": None, "assets/b-ZZZZ.css": B_CSS})
        rc, out = self.rebase(new)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.result("fixture/0001")[0], "carries")

    def test_anchor_gone_needs_a_new_patch_and_exit_1(self):
        new = self.f.new_tree(**{"a.js": A_JS.replace("overlayInput", "somethingElse")})
        rc, out = self.rebase(new)
        self.assertEqual(rc, 1)
        res, rep = self.result("fixture/0001")
        self.assertEqual(res, "needs-new-patch")
        self.assertFalse(rep["ok"])
        self.assertIn("needs-new-patch", out)
        self.assertIn("overlayInput", open(self.f.root + "/rep/rebase-report.md").read())

    def test_removed_target_is_broken(self):
        rc, out = self.rebase(self.f.new_tree(**{"a.js": None}))
        self.assertEqual(rc, 1)
        self.assertEqual(self.result("fixture/0001")[0], "needs-new-patch")

    def test_glob_target_with_no_file_left_is_broken(self):
        rc, out = self.rebase(self.f.new_tree(**{"assets/b-AAAA.css": None}))
        self.assertEqual(rc, 1)

    def test_write_repins_only_what_still_applies(self):
        changed = A_JS + "// new upstream line\n"
        rc, out = self.rebase(self.f.new_tree(**{"a.js": changed}), "--write")
        self.assertEqual(rc, 0, out)
        self.assertIn(sha(changed), self.f.r("upstream/fixture/patches/0001-adapter.yaml"))
        self.assertNotIn(sha(A_JS), self.f.r("upstream/fixture/patches/0001-adapter.yaml"))
        # a second run finds nothing to do
        rc, out = self.rebase(self.f.new_tree(**{"a.js": changed}), "--write")
        self.assertEqual(rc, 0)
        self.assertEqual(json.load(open(self.f.root + "/rep/rebase-report.json"))["written"], [])

    def test_write_leaves_a_broken_patch_flagged(self):
        broken = A_JS.replace("overlayInput", "somethingElse")
        rc, _ = self.rebase(self.f.new_tree(**{"a.js": broken}), "--write")
        self.assertEqual(rc, 1)
        self.assertIn(sha(A_JS), self.f.r("upstream/fixture/patches/0001-adapter.yaml"))

    def test_write_fills_a_null_baseline(self):
        p = "upstream/fixture/patches/0001-adapter.yaml"
        self.f.w(p, self.f.r(p).replace("upstream_sha256: " + sha(A_JS), "upstream_sha256: null"))
        rc, out = self.rebase(self.f.new_tree(), "--write")
        self.assertEqual(rc, 0, out)
        self.assertIn(sha(A_JS), self.f.r(p))

    def test_write_keeps_a_quoted_hash_quoted(self):
        p = "upstream/fixture/patches/0001-adapter.yaml"
        self.f.w(p, self.f.r(p).replace("upstream_sha256: " + sha(A_JS), 'upstream_sha256: "%s"' % sha(A_JS)))
        changed = A_JS + "// n\n"
        rc, out = self.rebase(self.f.new_tree(**{"a.js": changed}), "--write")
        self.assertEqual(rc, 0, out)
        self.assertIn('upstream_sha256: "%s"' % sha(changed), self.f.r(p))

    def test_source_diff_classes(self):
        def go(new_d_c):
            d = tempfile.mkdtemp(prefix="upsrc-")
            os.makedirs(d + "/src")
            open(d + "/src/d.c", "w").write(new_d_c)
            r = self.f.run("rebase", "--upstream", "fixture", "--tree", "src", "--new", d, "--report-dir", self.f.root + "/rep")
            return r
        # 1. an offset (lines added above the hunk) still applies cleanly
        rc, out = go("new header\nnew header 2\n" + D_C)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.result("fixture/0003")[0], "applies", out)
        # 2. the context was edited a little: needs fuzz -> review (not broken)
        rc, out = go(D_C.replace("line 18\n", "line eighteen\n").replace("line 22\n", "line twenty-two\n"))
        self.assertEqual(self.result("fixture/0003")[0], "review", out)
        self.assertEqual(rc, 0)
        # 3. the hunk's anchor lines are gone: broken, the failing hunk is named
        rc, out = go("totally\ndifferent\ncontent\n" * 20)
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.result("fixture/0003")[0], "needs-new-patch")
        self.assertIn("FAILED", open(self.f.root + "/rep/rebase-report.md").read())
        # 4. the file is gone
        d = tempfile.mkdtemp(prefix="upsrc-")
        os.makedirs(d + "/src")
        open(d + "/src/other.c", "w").write("x\n")
        rc, out = self.f.run("rebase", "--upstream", "fixture", "--tree", "src", "--new", d, "--report-dir", self.f.root + "/rep")
        self.assertEqual(rc, 1)
        self.assertIn("not in the tree", open(self.f.root + "/rep/rebase-report.md").read())

    def test_probes_run_against_the_new_binary_only(self):
        rc, out = self.rebase(self.f.new_tree())
        self.assertEqual(self.result("fixture/0002")[0], "carries")
        p = "upstream/fixture/patches/0002-probe.yaml"
        self.f.w(p, self.f.r(p).replace('"--beta"]', '"--gamma"]'))
        rc, out = self.rebase(self.f.new_tree())
        self.assertEqual(rc, 1)
        self.assertEqual(self.result("fixture/0002")[0], "dependency-broken")

    def test_no_new_dir_is_probes_only(self):
        rc, out = self.f.run("rebase", "--upstream", "fixture", "--tree", "bin", "--binary", sys.executable, "--no-report")
        self.assertEqual(rc, 0, out)
        self.assertIn("carries", out)

    def test_bad_new_dir(self):
        rc, out = self.f.run("rebase", "--upstream", "fixture", "--new", "/nonexistent-dir-x", "--no-report")
        self.assertEqual(rc, 2)


class RefreshGateTests(Base):
    """The refresh tool's patch gate: broken patches stop the mirror from being replaced; --accept-broken does not."""

    @classmethod
    def refresh_mod(cls):
        spec = importlib.util.spec_from_file_location("refresh_tool", REFRESH)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m

    def gate(self, new, accept):
        m = self.refresh_mod()
        # the fixture registry is named `fixture` with a `web` tree; no real binary is involved
        return m.patch_gate(new, None, accept, repo=self.f.root, tool=TOOL, upstream="fixture", tree="web")

    def test_clean_goes_ahead_and_repins(self):
        changed = A_JS + "// more\n"
        self.assertTrue(self.gate(self.f.new_tree(**{"a.js": changed}), False))
        self.assertIn(sha(changed), self.f.r("upstream/fixture/patches/0001-adapter.yaml"))

    def test_broken_is_refused_and_not_repinned(self):
        new = self.f.new_tree(**{"a.js": A_JS.replace("overlayInput", "x")})
        self.assertFalse(self.gate(new, False))
        self.assertIn(sha(A_JS), self.f.r("upstream/fixture/patches/0001-adapter.yaml"))
        self.assertTrue(os.path.isfile(self.f.root + "/upstream/fixture/rebase-report.md"), "the report is written even when refused")

    def test_accept_broken_goes_ahead_and_still_writes_the_report(self):
        new = self.f.new_tree(**{"a.js": A_JS.replace("overlayInput", "x")})
        self.assertTrue(self.gate(new, True))
        self.assertTrue(os.path.isfile(self.f.root + "/upstream/fixture/rebase-report.json"))
        self.assertIn(sha(A_JS), self.f.r("upstream/fixture/patches/0001-adapter.yaml"), "a broken patch stays flagged (old hash)")


class ProvenanceTests(unittest.TestCase):
    """scripts/upstream-patches is a BORROWED copy: ai-orchestrator project-patterns/upstream-patch-queue is the source of truth."""

    def test_body_hash_in_the_header_matches(self):
        r = subprocess.run([sys.executable, "-I", TOOL, "selfcheck"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_a_local_edit_is_detected(self):
        d = tempfile.mkdtemp()
        try:
            p = os.path.join(d, "upstream-patches")
            open(p, "w").write(open(TOOL).read() + "\n# local edit\n")
            r = subprocess.run([sys.executable, "-I", p, "selfcheck"], capture_output=True, text=True)
            self.assertEqual(r.returncode, 1, r.stdout)
            self.assertIn("DRIFT", r.stdout)
        finally:
            shutil.rmtree(d)

    def test_equals_the_orchestrator_copy_when_it_is_at_hand(self):
        src = os.environ.get("AIO_UPSTREAM_PATCHES_SRC") or os.path.expanduser(
            "~/ai-orchestrator-clones/upstream-patch-queue/project-patterns/upstream-patch-queue/files/scripts/upstream-patches")
        if not os.path.isfile(src):
            self.skipTest("no ai-orchestrator copy at %s (set AIO_UPSTREAM_PATCHES_SRC)" % src)
        r = subprocess.run([sys.executable, "-I", TOOL, "selfcheck", "--against", src], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


class RealRegistryTests(unittest.TestCase):
    """THIS repository's registry against THIS tree (no binary needed; probes are skipped when Selkies is not installed)."""

    def run_tool(self, *a):
        r = subprocess.run([sys.executable, "-I", TOOL, "--root", ROOT] + list(a), capture_output=True, text=True)
        return r.returncode, r.stdout + r.stderr

    def test_check_is_clean(self):
        rc, out = self.run_tool("check")
        self.assertEqual(rc, 0, out)

    def test_every_selkies_adapter_in_the_shell_is_catalogued(self):
        """Every `upstream-patch:` marker in the shell resolves to a record and the other way round (check proves it); here: the
        catalogue is not empty and covers the adapters that exist."""
        rc, out = self.run_tool("status", "--upstream", "selkies", "--json")
        rep = json.loads(subprocess.run([sys.executable, "-I", TOOL, "--root", ROOT, "check", "--upstream", "selkies", "--json"],
                                        capture_output=True, text=True).stdout)
        refs = {p["ref"]: p["kind"] for p in rep["upstreams"]["selkies"]["patches"]}
        self.assertGreaterEqual(sum(1 for k in refs.values() if k == "runtime-adapter"), 12)
        self.assertGreaterEqual(sum(1 for k in refs.values() if k == "behaviour-dependency"), 6)
        shell = open(os.path.join(ROOT, "selkies", "selkies-shell.js")).read()
        for ref, kind in refs.items():
            if kind == "runtime-adapter":
                self.assertIn("upstream-patch: " + ref, shell, ref)

    def test_grd_patches_live_in_the_registry(self):
        self.assertTrue(os.path.isfile(os.path.join(ROOT, "upstream", "gnome-remote-desktop", "patches", "0001-handover-method-call.patch")))
        self.assertFalse(os.path.exists(os.path.join(ROOT, "patches")), "patches/ moved to upstream/gnome-remote-desktop/")

    def test_selkies_pins_agree(self):
        rc, out = self.run_tool("check", "--upstream", "selkies", "--no-probes")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("[pins]", out)


if __name__ == "__main__":
    unittest.main(verbosity=1)
