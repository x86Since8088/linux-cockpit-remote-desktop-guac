#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
#
# Developer tool (NOT installed): mirror the web client that a pinned Selkies release embeds into
# selkies-web/, and build the SANDBOX SHELL around it.
#
#   selkies/edy-rdp-selkies-client-refresh.py --selkies /opt/selkies/bin/selkies --out selkies-web [--session xterm]
#   selkies/edy-rdp-selkies-client-refresh.py --rebuild --out selkies-web     # re-inline the shell, no crawl
#
# Run as an UNPRIVILEGED user. The crawl starts `selkies session` on a throwaway unix socket with a
# throwaway password, fetches every file the client references, and kills it. Then it BUILDS:
#   * the client files, unmodified (MPL-2.0, see NOTICE.txt), kept as plain data files;
#   * selkies-files.json: version, entry order, stylesheets and the SHA-256 of every file. The plugin page
#     fetches and hash-checks them and hands them to the sandboxed frame over a MessagePort;
#   * index.html: a minimal document whose ONLY script is selkies/selkies-shell.js, inlined verbatim;
#   * manifest.json: the Cockpit package manifest with a Content-Security-Policy that pins that script's
#     SHA-256 (no 'unsafe-inline' for scripts, no external script, no network except blob:/data:);
#   * VERSION: the server version this copy belongs to (the broker refuses a mismatch).
#
# PATCH GATE (docs/UPSTREAM-PATCHES.md): the crawl goes to a STAGING folder first. Before selkies-web/ is replaced,
# `scripts/upstream-patches rebase --upstream selkies --tree web-client --new <staging> --binary <selkies>` classifies every file and
# checks every patch record (our run-time adapters in selkies/selkies-shell.js, the server behaviour we rely on) against the NEW
# client and the NEW binary. While a patch is broken the refresh stops and selkies-web/ is left untouched; --accept-broken replaces it
# anyway (the report in upstream/selkies/rebase-report.md|json is written either way, and the broken patches stay flagged).
import argparse
import base64
import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SHELL_SRC = os.path.join(HERE, "selkies-shell.js")
REPO = os.path.dirname(HERE)
PATCH_TOOL = os.path.join(REPO, "scripts", "upstream-patches")


# The client's Opus decoder/encoder workers import this codec by URL at run time, so no file of the client
# references it in a way the crawl below would follow. Seed the crawl with it (selkies-shell.js turns these
# files into blob: URLs, see its codec handling).
CODEC_SEEDS = ["codecs/libopus-wasm/index.js", "codecs/libopus-wasm/libopus.generated.js",
               "codecs/libopus-wasm/LICENSE", "codecs/libopus-wasm/THIRD_PARTY_NOTICES.md"]


def csp_for(script_hash):
    # script-src: the one inline shell (by hash) and blob: (the modules the shell builds), plus
    # 'wasm-unsafe-eval' ONLY: the libopus codec (audio) is WebAssembly, and compiling any WebAssembly needs it.
    # It does not allow eval() or new Function(). NO 'unsafe-eval' and NO 'unsafe-inline' for scripts: measured, the Selkies 2.3.0 client runs without them (the 2026-12-05 spike
    # had assumed it needed eval). connect-src has NO http/ws/wss: the only transport is the MessagePort.
    # What has to stay: style-src 'unsafe-inline' (the client sets style attributes; removing it floods the
    # console with violations and loses styling) and blob:/data: for workers, media, images and fonts.
    return ("default-src 'none'; script-src 'sha256-%s' 'wasm-unsafe-eval' blob:; style-src 'unsafe-inline' blob:; "
            "img-src blob: data:; media-src blob: data:; worker-src blob:; font-src data:; connect-src blob: data:; "
            "base-uri 'none'; form-action 'none'; frame-ancestors 'self'" % script_hash)


def sha256_hex(b):
    return hashlib.sha256(b).hexdigest()


def build(out, version, entry=None, styles=None):
    """Write index.html, selkies-files.json, manifest.json, VERSION, NOTICE.txt around the client files in OUT."""
    info_path = os.path.join(out, "selkies-files.json")
    if entry is None:
        old = json.load(open(info_path))
        entry, styles = old["entry"], old["styles"]
    shell = open(SHELL_SRC, encoding="utf8").read()
    if "</script" in shell.lower():
        sys.exit("the shell must not contain a closing script tag")
    files = {}
    for root, _dirs, names in os.walk(out):
        for n in sorted(names):
            rel = os.path.relpath(os.path.join(root, n), out).replace(os.sep, "/")
            if rel in ("index.html", "manifest.json", "selkies-files.json", "VERSION", "NOTICE.txt"):
                continue
            files[rel] = sha256_hex(open(os.path.join(root, n), "rb").read())
    for e in list(entry) + list(styles):
        if e not in files:
            sys.exit("entry %s is not a shipped file" % e)
    modules = sorted(f for f in files if f.endswith(".js"))
    index = ('<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Selkies</title>'
             '<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">'
             '<style>html,body{margin:0;height:100%;background:#000;overflow:hidden}</style>'
             '<script>' + shell + '</script></head><body>'
             '<div id="app"></div><div id="root"></div><div id="touch-gamepad-host"></div></body></html>\n')
    open(os.path.join(out, "index.html"), "w", encoding="utf8").write(index)
    script_hash = base64.b64encode(hashlib.sha256(shell.encode("utf8")).digest()).decode()
    json.dump({"version": version, "entry": entry, "styles": styles, "modules": modules,
               "sha256": files}, open(info_path, "w"), indent=1, sort_keys=True)
    open(info_path, "a").write("\n")
    json.dump({"version": 0, "name": "guac-rdp-selkies", "content-security-policy": csp_for(script_hash)},
              open(os.path.join(out, "manifest.json"), "w"), indent=2)
    open(os.path.join(out, "manifest.json"), "a").write("\n")
    open(os.path.join(out, "VERSION"), "w").write(version + "\n")
    with open(os.path.join(out, "NOTICE.txt"), "w") as fh:
        fh.write("The client files in this directory (everything except index.html, manifest.json,\n"
                 "selkies-files.json, VERSION and this notice) are the web client of Selkies %s,\n"
                 "https://github.com/selkies-project/selkies, licensed MPL-2.0, mirrored unmodified.\n"
                 "index.html is a sandbox shell (selkies/selkies-shell.js); refresh with\n"
                 "selkies/edy-rdp-selkies-client-refresh.py; see docs/SELKIES.md.\n" % version)
    print("built selkies-web for Selkies", version, "script hash sha256-" + script_hash)


class UConn(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost")
        self._p = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.connect(self._p)


# upstream-patch: selkies/0026
def patch_gate(stage, selkies_bin, accept_broken, repo=None, tool=None, upstream="selkies", tree="web-client"):
    """Run the patch rebase against the freshly crawled client in STAGE (and the new binary). True = go ahead and replace the mirror.
    Broken patches stop the refresh unless ACCEPT_BROKEN; the report is written either way. The patches that still apply are re-pinned
    (upstream_sha256) only when the refresh goes ahead."""
    repo, tool = repo or REPO, tool or PATCH_TOOL
    if not os.path.isfile(tool):
        sys.exit("cannot check the patches: %s is missing" % tool)
    base = [sys.executable, tool, "--root", repo, "rebase", "--upstream", upstream, "--tree", tree, "--new", stage]
    if selkies_bin and os.path.isfile(selkies_bin):
        base += ["--binary", selkies_bin]
    rc = subprocess.run(base).returncode
    if rc == 2:
        sys.exit("the patch check could not run (see above); fix that first")
    if rc != 0 and not accept_broken:
        return False
    subprocess.run(base + ["--write", "--no-report"], stdout=subprocess.DEVNULL)
    if rc != 0:
        print("WARNING: --accept-broken: replacing selkies-web/ while patches are broken (see the report)", file=sys.stderr)
    return True


def crawl(a, version, stage):
    tmp = tempfile.mkdtemp(prefix="selkies-refresh-")
    os.chmod(tmp, 0o700)
    sock, pwf, pw = os.path.join(tmp, "s.sock"), os.path.join(tmp, "pw"), secrets.token_urlsafe(24)
    with open(pwf, "w") as fh:
        fh.write(pw)
    env = dict(os.environ, XDG_RUNTIME_DIR=tmp)
    proc = subprocess.Popen([a.selkies, "session", "--session", a.session, "--use-cpu=true", "--encoder=h264enc",
                             "--unix-socket=" + sock, "--basic-auth-user=edy", "--basic-auth-password-file=" + pwf],
                            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        for _ in range(100):
            if os.path.exists(sock):
                break
            time.sleep(0.2)
        else:
            sys.exit("selkies did not start")
        auth = "Basic " + base64.b64encode(("edy:" + pw).encode()).decode()

        def get(p):
            c = UConn(sock)
            c.request("GET", "/" + p, headers={"Authorization": auth})
            r = c.getresponse()
            return r.status, r.read()
        shutil.rmtree(stage, ignore_errors=True)
        seen, queue = {}, ["", "selkies-core.js"] + CODEC_SEEDS
        index_html = ""
        while queue:
            p = queue.pop()
            if p in seen:
                continue
            st, body = get(p)
            seen[p] = st
            if st != 200:
                continue
            name = p or "index.html"
            if name == "index.html":
                index_html = body.decode("utf8", "ignore")
            elif not name.endswith("manifest.json") and name != "icon-512.png":
                os.makedirs(os.path.dirname(os.path.join(stage, name)) or stage, exist_ok=True)
                with open(os.path.join(stage, name), "wb") as fh:
                    fh.write(body)
            if name.endswith((".js", ".html", ".css")) and not name.startswith("codecs/"):
                for ref in re.findall(r'(?:\./|/|["`\'(])((?:assets/)?[A-Za-z0-9_.-]+\.(?:js|css|png|json|wasm|svg|woff2?|ico|webp))',
                                      body.decode("utf8", "ignore")):
                    if ref not in seen and ref != "manifest.json":
                        queue.append(ref)
        for k, v in sorted(seen.items()):
            print(v, k or "index.html")
    finally:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            pass
        shutil.rmtree(tmp, ignore_errors=True)
    # the document order the client's own index.html loads things in
    entry = [m.group(1).lstrip("./") for m in re.finditer(r'<script[^>]*type="module"[^>]*\ssrc="([^"]+)"', index_html)]
    styles = [m.group(1).lstrip("./") for m in re.finditer(r'<link[^>]*rel="stylesheet"[^>]*href="([^"]+)"', index_html)]
    if not entry:
        sys.exit("could not find the client's module scripts in its index.html")
    return entry, styles


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--selkies", default="/opt/selkies/bin/selkies")
    ap.add_argument("--out", required=True)
    ap.add_argument("--session", default="xterm")
    ap.add_argument("--accept-broken", action="store_true",
                    help="replace selkies-web/ even though patch records are broken against the new client (the report is still written)")
    ap.add_argument("--rebuild", action="store_true", help="re-inline the shell and recompute hashes; no crawl")
    a = ap.parse_args()
    if a.rebuild:
        build(a.out, open(os.path.join(a.out, "VERSION")).read().strip())
        return
    if os.geteuid() == 0:
        sys.exit("run this as an unprivileged user")
    m = re.match(r"selkies (\d+\.\d+\.\d+)", subprocess.run([a.selkies, "--version"], capture_output=True, text=True).stdout)
    if not m:
        sys.exit("cannot read the Selkies version")
    stage = os.path.abspath(a.out).rstrip("/") + ".stage"
    entry, styles = crawl(a, m.group(1), stage)
    if not patch_gate(stage, a.selkies, a.accept_broken):
        shutil.rmtree(stage, ignore_errors=True)
        sys.exit("REFUSED: patch records are broken against Selkies %s (report: upstream/selkies/rebase-report.md). %s is untouched. "
                 "Fix the patches (docs/UPSTREAM-PATCHES.md) or pass --accept-broken." % (m.group(1), a.out))
    shutil.rmtree(a.out, ignore_errors=True)
    os.rename(stage, a.out)
    build(a.out, m.group(1), entry, styles)


if __name__ == "__main__":
    main()
