#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
"""Capture what the Selkies start script does in each mode, as plain data: the environment the session program gets (the
variables the one-offs set), the Selkies argument list, the files created, and the calls the X11 helper makes. Used twice:
  * once on the code BEFORE the shim engine (1.17.2): `python3 tests/golden/modes_harness.py OLD_SCRIPT_DIR > tests/golden/modes.json`
  * by tests/shims_test.py on the converted code, which must produce the same data (design 10.5: identical behaviour).
Nothing here touches the host: private temp directories, a fake `selkies` binary, recorders for xhost/systemctl/dbus."""
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import time

ME = os.getuid()
WATCH = ("DISABLE_WAYLAND", "GDK_BACKEND", "QT_QPA_PLATFORM", "SDL_VIDEODRIVER", "MOZ_ENABLE_WAYLAND", "ELECTRON_OZONE_PLATFORM_HINT",
         "CLUTTER_BACKEND", "XDG_SESSION_TYPE", "GDK_DEBUG", "GTK_USE_PORTAL", "GIO_USE_PORTALS", "ADW_DISABLE_PORTAL", "WAYLAND_DISPLAY",
         "DISPLAY", "XAUTHORITY", "EDY_RDP_SELKIES_INVOCATION", "DBUS_SESSION_BUS_ADDRESS", "PULSE_SINK")
MODES = [("login", "desktop"), ("login", "app"), ("companion", "desktop"), ("companion", "app")]


def norm(text, t):
    import pwd
    return text.replace(t, "<T>").replace("localuser:" + pwd.getpwuid(ME).pw_name, "localuser:<U>")


def capture_one(script, runs_in, session, existing_gdk_debug=None, connection=None, transport=None):
    t = tempfile.mkdtemp(prefix="edy-golden-")
    rt = os.path.join(t, "rt"); d = os.path.join(rt, str(ME)); os.makedirs(d, mode=0o700)
    secret = os.path.join(t, "secret"); os.makedirs(secret)
    for n in ("%d.pw" % ME, "%d-app-gimp.pw" % ME):
        open(os.path.join(secret, n), "w").write("x")
    prof = {"id": "gimp", "name": "Gimp", "command": ["/usr/bin/gimp"], "runs_in": runs_in}
    open(os.path.join(secret, "%d-app-gimp.json" % ME), "w").write(json.dumps(prof)); os.chmod(os.path.join(secret, "%d-app-gimp.json" % ME), 0o600)
    bindir = os.path.join(t, "bin"); os.makedirs(bindir)
    log = os.path.join(t, "calls.log")
    for name in ("xhost", "systemctl", "dbus-update-activation-environment"):
        f = os.path.join(bindir, name)
        open(f, "w").write('#!/bin/sh\necho "%s $* DISPLAY=$DISPLAY XAUTHORITY=$XAUTHORITY" >> "%s"\n[ "$2" = show ] && echo active\nexit 0\n' % (name, log)); os.chmod(f, 0o755)
    open(os.path.join(d, "Xauthority"), "w").write("COOKIE")
    comp = os.path.join(t, "companions")
    open(comp, "w").write("%d %d bob-selkies\n" % (ME + 1, ME) if runs_in == "companion" else "%d %d bob-selkies\n" % (ME, ME + 1))
    fake = os.path.join(t, "fake-selkies")
    open(fake, "w").write('#!/bin/sh\nenv > "$0.environ"\nfor a in "$@"; do echo "$a"; done > "$0.args"\n'); os.chmod(fake, 0o755)
    cfg = os.path.join(t, "cfg"); os.makedirs(cfg)
    bus = socket.socket(socket.AF_UNIX); bus.bind(os.path.join(d, "bus"))
    base = {"PATH": bindir + ":/usr/bin:/bin", "HOME": t, "LANG": "C", "XDG_CONFIG_HOME": cfg, "XDG_RUNTIME_DIR": d,
            "EDY_RDP_SELKIES_RUNTIME_ROOT": rt, "EDY_RDP_SELKIES_SECRET_DIR": secret, "EDY_RDP_COMPANIONS_FILE": comp,
            "EDY_RDP_SELKIES_X11_WAIT": "3", "EDY_RDP_SELKIES_BIN": fake, "INVOCATION_ID": "inv-golden",
            "EDY_RDP_SELKIES_DATA_DIR": "/usr/share/edy-rdp/selkies-desktop", "EDY_RDP_SELKIES_APP_EXEC": "/x/edy-rdp-selkies-app-exec",
            "DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-0", "XDG_CURRENT_DESKTOP": "GNOME"}
    if existing_gdk_debug:
        base["GDK_DEBUG"] = existing_gdk_debug
    if connection:
        base["EDY_RDP_SELKIES_CONNECTION"] = connection      # the Connection profile the prepare phase handed over (1.25.5)
    if transport == "webrtc":                                # the WebRTC desktop (1.26.1): the prepare phase's hand-over, and a fake /sys/class/net
        base.update(EDY_RDP_SELKIES_TRANSPORT="webrtc", EDY_RDP_SELKIES_WEBRTC_PORT="34907", EDY_RDP_SELKIES_WEBRTC_IP="192.168.2.14")
        sysnet = os.path.join(t, "sysnet")
        for n in ("lo", "enp67s0", "bridge0", "wg0", "tailscale0", "podman0", "edywrtc0", "br-lab", "veth9a"):
            os.makedirs(os.path.join(sysnet, n))
        base["EDY_RDP_SELKIES_SYS_NET"] = sysnet
        open(os.path.join(secret, "%d.rtc.json" % ME), "w").write("{}")
    phase, extra = ("run", []) if session == "desktop" else ("run-app", ["gimp"])
    # the background helper `run` starts must not race the explicit one below: it gives up at once (wait 0)
    r = subprocess.run(["bash", script, phase, str(ME)] + extra, capture_output=True, text=True, env=dict(base, EDY_RDP_SELKIES_X11_WAIT="0"), timeout=60)
    time.sleep(0.3)
    out = {"rc": r.returncode}
    env = open(fake + ".environ").read().splitlines() if os.path.exists(fake + ".environ") else []
    out["env"] = sorted(norm(l, t) for l in env if l.split("=", 1)[0] in WATCH)
    xdd = [l for l in env if l.startswith("XDG_DATA_DIRS=")]
    out["xdg_data_dirs_has_selkies_dir_first_of_system"] = bool(xdd) and "/usr/share/edy-rdp/selkies-desktop:/usr/local/share:/usr/share" in xdd[0]
    out["args"] = sorted(norm(a, t) for a in (open(fake + ".args").read().splitlines() if os.path.exists(fake + ".args") else [])
                         if not a.startswith("--unix-socket") and not a.startswith("--basic-auth-password-file"))
    nowl = os.path.join(d, "edy-rdp-selkies-no-wayland")
    out["decoy"] = {"exists": os.path.lexists(nowl), "regular": os.path.isfile(nowl) and not os.path.islink(nowl), "empty": os.path.isfile(nowl) and os.path.getsize(nowl) == 0}
    pin = os.path.join(cfg, "selkies-desktop", "config")
    out["pin_config"] = open(pin).read() if os.path.exists(pin) else None
    # the X11 helper: a process of this unit run with a display, then x11-session, the activation of an app, and reap
    srv = subprocess.Popen(["sleep", "30"], env=dict(os.environ, EDY_RDP_SELKIES_INVOCATION="inv-golden", DISPLAY=":7", XAUTHORITY=os.path.join(d, "Xauthority")))
    try:
        env2 = dict(base, DISPLAY=":7", XAUTHORITY=os.path.join(d, "Xauthority"))
        if session == "desktop":
            subprocess.run(["bash", script, "x11-session", str(ME), "0"], env=env2, capture_output=True, timeout=60)
        else:
            subprocess.run(["bash", script, "x11-session-app", str(ME), "gimp", "0"], env=env2, capture_output=True, timeout=60)
            subprocess.run(["bash", script, "x11-activate-app", str(ME), "gimp"], env=env2, capture_output=True, timeout=60)
    finally:
        srv.kill(); srv.wait()
    files = {}
    for n in sorted(os.listdir(d)):
        p = os.path.join(d, n)
        if n.startswith(("xauth_", "edy-rdp-selkies-x11")):
            files[n] = {"mode": oct(stat.S_IMODE(os.stat(p).st_mode)), "content": norm(open(p).read(), t)}
    out["x11_files"] = files
    out["x11_calls"] = [norm(c, t) for c in (open(log).read().splitlines() if os.path.exists(log) else [])]
    if os.path.exists(log):
        os.unlink(log)
    subprocess.run(["bash", script, "reap" if session == "desktop" else "reap-app", str(ME)] + extra, env=dict(base, INVOCATION_ID=""),
                   capture_output=True, timeout=60)
    out["after_reap_files"] = sorted(n for n in os.listdir(d) if n.startswith(("xauth_", "edy-rdp-selkies-x11")))
    out["reap_calls"] = [norm(c, t) for c in (open(log).read().splitlines() if os.path.exists(log) else [])]
    bus.close()
    subprocess.run(["rm", "-rf", t])
    return out


def capture(script_dir):
    script = os.path.join(script_dir, "edy-rdp-selkies-start.sh")
    res = {}
    for runs_in, session in MODES:
        res["%s/%s" % (runs_in, session)] = capture_one(script, runs_in, session)
    res["login/desktop+gdk_debug"] = capture_one(script, "login", "desktop", "gl-disable")
    res["login/desktop+connection_lan"] = capture_one(script, "login", "desktop", None, "lan")
    res["login/desktop+webrtc"] = capture_one(script, "login", "desktop", None, None, "webrtc")
    return res


if __name__ == "__main__":
    json.dump(capture(sys.argv[1]), sys.stdout, indent=1, sort_keys=True)
    print()
