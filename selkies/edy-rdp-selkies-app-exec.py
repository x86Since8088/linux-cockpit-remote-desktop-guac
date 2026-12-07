#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
#
# edy-rdp-selkies-app-exec <app-id>
#
# The session command of a one-application Selkies session (docs/APPS.md): `edy-rdp-selkies-start run-app` starts
# `selkies session --session "<this program> <app-id>"`, and Selkies runs this as the user inside the session. It
#   * reads the profile the broker validated and stored root-owned for this user (<uid>-app-<id>.json in the secret dir,
#     an ACL entry for this one uid) and checks it again with the same code (edy_rdp_apps);
#   * builds the environment: the session's own (the X11-only variables the start script exported) plus the profile's
#     validated variables, never one on the deny list;
#   * for an app that hands off to a running instance of itself (Firefox) runs the Selkies-private wrapper instead;
#   * when the profile asks for a window manager other than Selkies' own, starts it (openbox maximising every normal
#     window, matchbox) before the app and stops it after;
#   * runs the program (an argument list: no shell), waits for it, and then STOPS THE UNIT: Selkies restarts an exited
#     session command, so the application exiting must end the session from here.
# Nothing here reads a file from the user's home as root; it runs as the user and only reads the one file addressed to it.
# edy-rdp:schema app-profile
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import edy_rdp_apps as A  # noqa: E402

LIBEXEC = os.environ.get("EDY_RDP_SELKIES_LIBEXEC") or os.path.dirname(os.path.abspath(__file__))
SECRET_DIR = os.environ.get("EDY_RDP_SELKIES_SECRET_DIR", "/run/edy-rdp-selkies-secret")
OPENBOX_RC = """<?xml version="1.0" encoding="UTF-8"?>
<openbox_config xmlns="http://openbox.org/3.4/rc"><applications>
<application type="normal"><maximized>yes</maximized><decor>no</decor></application>
</applications></openbox_config>
"""


def load_profile(app, schemas, secret_dir=SECRET_DIR, uid=None, owner_uid=0):
    """The stored profile of instance `app` for this uid: a regular, root-owned, not group/other-writable file, validated again."""
    uid = os.getuid() if uid is None else uid
    if not A.APP_ID_RE.match(app):
        raise ValueError("bad app id")
    path = os.environ.get("EDY_RDP_SELKIES_APP_FILE") or os.path.join(secret_dir, "%d-app-%s.json" % (uid, app))
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o022 or st.st_uid != owner_uid or st.st_size > A.MAX_PROFILE_BYTES:
            raise ValueError("the profile file has the wrong owner, mode or size")
        doc = json.loads(os.read(fd, A.MAX_PROFILE_BYTES + 1).decode("utf-8"))
    finally:
        os.close(fd)
    prof, err = A.validate_profile(doc, schemas)
    if prof is None:
        raise ValueError("invalid profile: %s" % err)
    if prof["id"] != app:
        raise ValueError("profile id does not match the instance")
    return prof


def build_argv(profile, schemas, libexec=LIBEXEC):
    """The argv to run: the profile's command, with the Selkies-private wrapper in place of an app that hands off to a running
    instance of itself (the wrapper exists in libexec; otherwise the command runs as given)."""
    argv = list(profile["command"])
    w = A.single_instance_wrapper(argv, schemas)
    if w:
        path = os.path.join(libexec, w)
        if os.access(path, os.X_OK):
            return [path] + argv[1:]
    return argv


def build_env(profile, schemas, base):
    env = dict(base)
    deny = schemas.profile.get("x-env-deny") or {}
    for k, v in (profile.get("env") or {}).items():
        if not A.env_denied(k, deny):
            env[k] = v
    env["EDY_RDP_SELKIES_APP"] = profile["id"]
    return env


def private_xauth(env, app):
    """The snap AppArmor profiles deny $XDG_RUNTIME_DIR/Xauthority (Selkies' X cookie) but allow /run/user/<uid>/xauth_*: copy
    the cookie there (0600, the user's own, a name of our own) and point XAUTHORITY at the copy for the application and the
    window manager. Returns the copy's path, or None (no cookie / cannot copy: the start script's xhost grant still applies)."""
    src, rt = env.get("XAUTHORITY"), env.get("XDG_RUNTIME_DIR")
    if not src or not rt or not os.path.isfile(src):
        return None
    dst = os.path.join(rt, "xauth_edy-rdp-selkies-app-%s" % app)
    tmp = dst + ".new"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as out, open(src, "rb") as f:
            out.write(f.read())
        os.replace(tmp, dst)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return None
    env["XAUTHORITY"] = dst
    return dst


def activate_portal_env(env, app, uid=None):
    """COMPANION accounts: import DISPLAY & co into the account's user manager (and recover a stuck xdg-desktop-portal) BEFORE the
    window manager and the program start, SYNCHRONOUSLY: the start script's phase x11-activate-app returns only when both import
    commands did (each is bounded to 5 s there). A program that asks for org.freedesktop.portal.Desktop right at its start then finds
    the display; imported later in the background, the call raced it and waited out xdg-desktop-portal's 120 s timeout. The phase does
    nothing for This login. Failure is a warning, never a failed start. Returns True when the phase ran and succeeded."""
    start = os.environ.get("EDY_RDP_SELKIES_START") or ""
    if not start:
        for n in ("edy-rdp-selkies-start", "edy-rdp-selkies-start.sh"):
            if os.path.isfile(os.path.join(LIBEXEC, n)):
                start = os.path.join(LIBEXEC, n)
                break
    if not start:
        return False
    try:
        r = subprocess.run([start, "x11-activate-app", str(os.getuid() if uid is None else uid), app], env=env, timeout=40,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    except (OSError, subprocess.SubprocessError) as e:
        print("edy-rdp-selkies-app-exec: activation environment not set (%s); continuing" % e, file=sys.stderr)
        return False
    if r.returncode != 0:
        print("edy-rdp-selkies-app-exec: activation environment not set (exit %d); continuing" % r.returncode, file=sys.stderr)
    if r.stderr:
        sys.stderr.write(r.stderr.decode("utf-8", "replace"))
    return r.returncode == 0


def workdir(profile):
    c = profile.get("cwd") or "~"
    if c == "~" or c.startswith("~/"):
        c = os.path.join(os.path.expanduser("~"), c[2:]) if c != "~" else os.path.expanduser("~")
    return c if os.path.isdir(c) else os.path.expanduser("~")


def start_wm(kind, env):
    """Start the window manager `kind` (openbox | matchbox) on the session's display; returns (Popen, tmpdir) or (None, None)."""
    if kind == "openbox" and shutil.which("openbox"):
        d = tempfile.mkdtemp(prefix="edy-rdp-openbox-", dir=env.get("XDG_RUNTIME_DIR") or None)
        rc = os.path.join(d, "rc.xml")
        with open(rc, "w") as fh:
            fh.write(OPENBOX_RC)
        return subprocess.Popen(["openbox", "--config-file", rc], env=env, stdin=subprocess.DEVNULL), d
    if kind == "matchbox" and shutil.which("matchbox-window-manager"):
        return subprocess.Popen(["matchbox-window-manager", "-use_titlebar", "no"], env=env, stdin=subprocess.DEVNULL), None
    return None, None


def stop_unit(app):
    """The application exited: end the session by stopping this unit (Selkies would start the command again). Fallback: TERM Selkies."""
    unit = "edy-rdp-selkies-app@%s.service" % app
    try:
        if subprocess.run(["systemctl", "--user", "stop", "--no-block", unit], timeout=15, capture_output=True).returncode == 0:
            return
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        os.kill(os.getppid(), signal.SIGTERM)
    except OSError:
        pass


def main(argv):
    if len(argv) != 2:
        print("usage: edy-rdp-selkies-app-exec <app-id>", file=sys.stderr)
        return 2
    app = argv[1]
    try:
        schemas = A.Schemas()
        prof = load_profile(app, schemas)
    except (OSError, ValueError, KeyError) as e:
        print("edy-rdp-selkies-app-exec: %s" % e, file=sys.stderr)
        stop_unit(app) if A.APP_ID_RE.match(app) else None
        return 3
    env = build_env(prof, schemas, os.environ)
    xauth = private_xauth(env, app)
    activate_portal_env(env, app)                          # companion: synchronous, before the window manager and the program
    wm, wmdir = start_wm(os.environ.get("EDY_RDP_SELKIES_APP_WM", "selkies"), env)
    if wm is not None:
        time.sleep(0.5)                                    # the window manager owns the screen before the first window maps
    child = None
    try:
        child = subprocess.Popen(build_argv(prof, schemas), env=env, cwd=workdir(prof), stdin=subprocess.DEVNULL)
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, lambda s, f: child.send_signal(s))
        rc = child.wait()
    except OSError as e:
        print("edy-rdp-selkies-app-exec: cannot run %s: %s" % (prof["command"][0], e), file=sys.stderr)
        rc = 127
    finally:
        if wm is not None:
            wm.terminate()
        if wmdir:
            shutil.rmtree(wmdir, ignore_errors=True)
        if xauth:
            try:
                os.unlink(xauth)
            except OSError:
                pass
    stop_unit(app)
    return rc if rc >= 0 else 128 - rc


if __name__ == "__main__":
    sys.exit(main(sys.argv))
