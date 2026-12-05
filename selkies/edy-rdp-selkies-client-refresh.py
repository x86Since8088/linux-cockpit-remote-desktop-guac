#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
#
# Developer tool (NOT installed): mirror the web client that a pinned Selkies release embeds
# into selkies-web/, so cockpit-ws serves it as ordinary package files. Run it as an
# UNPRIVILEGED user on a host that has the pinned Selkies installed, whenever the pin moves:
#
#   selkies/edy-rdp-selkies-client-refresh.py --selkies /opt/selkies/bin/selkies \
#       --out selkies-web [--session xterm]
#
# What it does: start `selkies session` on a throwaway unix socket with a throwaway password,
# crawl every file the client references, kill it, then (1) insert the broker
# WebSocket shim ahead of the client's own scripts, (2) write VERSION (the server version the
# copy belongs to; the broker refuses to offer Selkies when it differs from the installed
# server) and (3) write the package manifest.json with the client's CSP.
# The client files are Selkies' (MPL-2.0, see selkies-web/NOTICE.txt); only index.html is edited.
import base64, http.client, json, os, re, secrets, shutil, signal, socket, subprocess, sys, tempfile, time
import argparse

# The shim talks to window.parent.GuacSelkies (the plugin page owns the broker stream and the key),
# so the iframe needs no cockpit.js of its own.
SHIM_TAGS = '<script src="selkies-shim.js"></script>' 
# Selkies needs eval + blob workers/media, which Cockpit's default package CSP forbids. They are
# granted to THIS package only (the iframe), never to the guac-rdp page that embeds it.
CSP = ("default-src 'self' 'unsafe-inline'; connect-src 'self' ws: wss: blob: data:; "
       "img-src 'self' data: blob:; media-src 'self' blob: data:; worker-src 'self' blob: data:; "
       "script-src 'self' 'unsafe-inline' 'unsafe-eval' blob:; style-src 'self' 'unsafe-inline'; "
       "font-src 'self' data:; frame-ancestors 'self'")


class UConn(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost")
        self._p = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.connect(self._p)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--selkies", default="/opt/selkies/bin/selkies")
    ap.add_argument("--out", required=True)
    ap.add_argument("--session", default="xterm")
    a = ap.parse_args()
    if os.geteuid() == 0:
        sys.exit("run this as an unprivileged user")
    ver_line = subprocess.run([a.selkies, "--version"], capture_output=True, text=True).stdout
    m = re.match(r"selkies (\d+\.\d+\.\d+)", ver_line)
    if not m:
        sys.exit("cannot read the Selkies version: %r" % ver_line)
    version = m.group(1)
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
        seen, queue = {}, ["", "selkies-core.js", "manifest.json", "icon.png", "icon-512.png"]
        shutil.rmtree(a.out, ignore_errors=True)
        while queue:
            p = queue.pop()
            if p in seen:
                continue
            st, body = get(p)
            seen[p] = st
            if st != 200:
                continue
            name = p or "index.html"
            os.makedirs(os.path.dirname(os.path.join(a.out, name)) or a.out, exist_ok=True)
            with open(os.path.join(a.out, name), "wb") as fh:
                fh.write(body)
            if name.endswith((".js", ".html", ".css")):
                for ref in re.findall(r'(?:\./|/|["`\'(])((?:assets/)?[A-Za-z0-9_.-]+\.(?:js|css|png|json|wasm|svg|woff2?|ico|webp|mp3|ogg))',
                                      body.decode("utf8", "ignore")):
                    if ref not in seen:
                        queue.append(ref)
        for k, v in sorted(seen.items()):
            print(v, k or "index.html")
    finally:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            pass
        shutil.rmtree(tmp, ignore_errors=True)
    idx = os.path.join(a.out, "index.html")
    html = open(idx, encoding="utf8").read()
    if "selkies-shim.js" not in html:
        html = html.replace("<head>", "<head>" + SHIM_TAGS, 1)
    open(idx, "w", encoding="utf8").write(html)
    open(os.path.join(a.out, "VERSION"), "w").write(version + "\n")
    # ONE manifest.json is both Cockpit's package manifest and the client's PWA manifest
    # (the page links "manifest.json"); Cockpit ignores the PWA keys and the browser the rest.
    mp = os.path.join(a.out, "manifest.json")
    man = json.load(open(mp)) if os.path.exists(mp) else {}
    # "name" is the Cockpit package name (the URL segment); the client's PWA name is not needed here
    man.update({"version": 0, "name": "guac-rdp-selkies", "content-security-policy": CSP})
    with open(mp, "w") as fh:
        json.dump(man, fh, indent=2)
        fh.write("\n")
    with open(os.path.join(a.out, "NOTICE.txt"), "w") as fh:
        fh.write("The files in this directory (except index.html's one inserted script tag, selkies-shim.js,\n"
                 "VERSION and manifest.json's cockpit keys) are the web client of Selkies %s,\n"
                 "https://github.com/selkies-project/selkies, licensed MPL-2.0, mirrored unmodified.\n"
                 "Refresh with selkies/edy-rdp-selkies-client-refresh.py; see docs/SELKIES.md.\n" % version)
    print("selkies-web refreshed for Selkies", version)


if __name__ == "__main__":
    main()
