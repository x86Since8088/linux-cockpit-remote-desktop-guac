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
#   * applies the shims that match the application (docs/SHIMS.md): the wrapper of an app that hands off to a running instance of
#     itself (Firefox: its own profile), the snap-readable X cookie copy, the companion's activation environment;
#   * when the profile asks for a window manager other than Selkies' own, starts it (openbox maximising every normal
#     window, matchbox) before the app and stops it after;
#   * runs the program (an argument list: no shell), waits for it, and then STOPS THE UNIT: Selkies restarts an exited
#     session command, so the application exiting must end the session from here.
# Nothing here reads a file from the user's home as root; it runs as the user and only reads the one file addressed to it.
# edy-rdp:schema app-profile
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import edy_rdp_apps as A  # noqa: E402
import edy_rdp_shims as SH  # noqa: E402
import edy_rdp_shim_run as SR  # noqa: E402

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
    return A.load_profile_file(path, schemas, app, owner_uid)


def build_argv(profile, schemas, libexec=LIBEXEC, plan=None):
    """The argv to run: the profile's command, run through the wrapper of the matching shim (`plan`, from the shim engine) when one
    applies and the engine's program exists in libexec; otherwise the command as given."""
    argv = list(profile["command"])
    return plan.argv(argv, libexec) if plan is not None else argv


def build_env(profile, schemas, base):
    env = dict(base)
    deny = schemas.profile.get("x-env-deny") or {}
    for k, v in (profile.get("env") or {}).items():
        if not A.env_denied(k, deny):
            env[k] = v
    env["EDY_RDP_SELKIES_APP"] = profile["id"]
    return env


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


def shim_plan(app, prof, env):
    """The launcher's part of the shims (SR.run_launch_stage). A shim engine that cannot start is a warning here, never a failed
    launch: the start script has already refused to start the session if a shipped shim did not load."""
    try:
        ctx, entries, _ = SR.user_context("app", app, prof)
        ctx.runtime_dir = env.get("XDG_RUNTIME_DIR") or ctx.runtime_dir
        return SR.run_launch_stage(entries, ctx, env)
    except (OSError, ValueError, KeyError, SH.ShimError) as e:
        print("edy-rdp-selkies-app-exec: shims not applied (%s); continuing" % e, file=sys.stderr)
        return SR.LaunchPlan()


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
    plan = shim_plan(app, prof, env)                       # the shims: snap-readable cookie copy (XAUTHORITY of the program and the wm), wrapper
    activate_portal_env(env, app)                          # companion: synchronous, before the window manager and the program
    wm, wmdir = start_wm(os.environ.get("EDY_RDP_SELKIES_APP_WM", "selkies"), env)
    if wm is not None:
        time.sleep(0.5)                                    # the window manager owns the screen before the first window maps
    child = None
    try:
        child = subprocess.Popen(build_argv(prof, schemas, LIBEXEC, plan), env=env, cwd=workdir(prof), stdin=subprocess.DEVNULL)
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
        plan.cleanup()
    stop_unit(app)
    return rc if rc >= 0 else 128 - rc


if __name__ == "__main__":
    sys.exit(main(sys.argv))
