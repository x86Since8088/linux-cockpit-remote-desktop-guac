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
#   * runs the program (an argument list: no shell) in its OWN process group, waits for it, and then STOPS THE UNIT: Selkies restarts
#     an exited session command, so the application exiting must end the session from here. EXCEPT when the owner asked for a
#     RESTART (below): the program is then run again inside this same session (same unit, display, Selkies stream and session id);
#   * serves the session's CONTROL CHANNEL (edy_rdp_appctl: a UNIX socket in this user's runtime directory that only the root broker may
#     use): close (WM_DELETE_WINDOW to the application's windows, SIGTERM of its process group after a grace period if none
#     answers), force quit (SIGKILL of the group), restart, the recent log, and file upload/download confined to the working folder;
#   * keeps the program's stdout/stderr in a per-session ring (last 2000 lines or 256 KiB, 0600, in the runtime directory) and still
#     passes every line on to the unit's journal.
# Nothing here reads a file from the user's home as root; it runs as the user and only reads the one file addressed to it.
# edy-rdp:schema app-profile
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import edy_rdp_apps as A  # noqa: E402
import edy_rdp_appctl as CT  # noqa: E402
import edy_rdp_shims as SH  # noqa: E402
import edy_rdp_shim_run as SR  # noqa: E402
import edy_rdp_wintrack as WT  # noqa: E402

LIBEXEC = os.environ.get("EDY_RDP_SELKIES_LIBEXEC") or os.path.dirname(os.path.abspath(__file__))
SECRET_DIR = os.environ.get("EDY_RDP_SELKIES_SECRET_DIR", "/run/edy-rdp-selkies-secret")
CTL_ALLOWED_UIDS = (0,)                  # who may use the control socket: the root broker, nobody else (not even the application)
CLOSE_GRACE = 10                         # seconds a polite close may take before the program's group gets SIGTERM
TERM_GRACE = 5                           # seconds a restart waits after SIGTERM before SIGKILL
RESTARTS_PER_MINUTE = 5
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


BROKER_SOCK = os.environ.get("EDY_RDP_BROKER_SOCK", "/run/edy-rdp/selkies.sock")


def push_ended(app, reason, keep=False, sock_path=None, timeout=1.5):
    """Tell the broker NOW that this application ended (reason: exited | last-window-closed | dbus-name-lost), so the pop-out closes at
    once instead of when the 2 s sweep sees the unit go. The broker authenticates this by SO_PEERCRED and this process's unit cgroup,
    not by anything in the message. Best effort: on any failure the broker's sweep is the fallback. Returns True when the broker answered ok."""
    import json
    import socket
    import struct
    payload = json.dumps({"op": "app-ended", "app": app, "reason": reason, "keep": bool(keep)}).encode()
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(timeout)
            s.connect(sock_path or BROKER_SOCK)
            s.sendall(struct.pack(">IB", len(payload) + 1, 0) + payload)
            head = s.recv(5)                                    # the answer (its content is not needed); waiting keeps the order: ended, then stopped
            return len(head) == 5
    except (OSError, ValueError):
        return False


_XENV_LOCK = threading.Lock()


def _open_display(display, env):
    """Open the display with the application's own DISPLAY and XAUTHORITY (python-xlib reads the cookie path from os.environ only, so
    it is set for the duration of the call). The launcher's own environment can hold another session's cookie file."""
    if not env:
        return display.Display()
    with _XENV_LOCK:
        old = {k: os.environ.get(k) for k in ("DISPLAY", "XAUTHORITY")}
        try:
            for k in old:
                if env.get(k):
                    os.environ[k] = env[k]
                else:
                    os.environ.pop(k, None)
            return display.Display(env.get("DISPLAY") or None)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def _client_windows(d, X, marks):
    """The viewable top-level client windows of display `d` (a frame's children too): what x_close_windows closes and x_window_count counts."""
    def client(w):
        try:
            a = w.get_attributes()
            if a.override_redirect or a.map_state != X.IsViewable:
                return False
            return bool(marks.intersection(w.list_properties()))
        except Exception:                               # noqa: BLE001 -- a window that went away
            return False
    wins = []
    for c in d.screen().root.query_tree().children:
        if client(c):
            wins.append(c)
            continue
        try:
            wins.extend(g for g in c.query_tree().children if client(g))
        except Exception:                               # noqa: BLE001
            pass
    return wins


def open_display_for(env):
    """The opener the window tracker and the window commands use: a python-xlib Display on the application's own DISPLAY/XAUTHORITY."""
    def opener():
        from Xlib import display
        return _open_display(display, env)
    return opener


def dbus_name_has_owner(name, env=None):
    """True/False: does `name` have an owner on the session bus (gdbus, an argument list, no shell); None when it cannot be asked."""
    try:
        r = subprocess.run(["gdbus", "call", "--session", "--dest", "org.freedesktop.DBus", "--object-path", "/org/freedesktop/DBus",
                            "--method", "org.freedesktop.DBus.NameHasOwner", name], env=env, timeout=5, stdin=subprocess.DEVNULL,
                           capture_output=True)
    except (OSError, subprocess.SubprocessError):
        return None
    out = r.stdout.decode("utf-8", "replace")
    return True if r.returncode == 0 and "true" in out else False if r.returncode == 0 and "false" in out else None


def x_close_windows(env=None, why=None):
    """Ask every top-level window of the session's display to close (ICCCM WM_DELETE_WINDOW ClientMessage), the polite close that lets
    the application ask to save. Uses python3-xlib (already a prerequisite: the bridge clipboard helper) over the session's DISPLAY and
    XAUTHORITY: `env` is the environment the application gets (default: this process's). Returns (windows found, close requests sent), or
    (None, None) when python-xlib or the display is unavailable, with the reason appended to the list `why`. Selkies' own
    window manager may reparent a window into a frame, so a frame's children are looked at too."""
    try:
        from Xlib import X, Xatom, display, protocol
    except ImportError:
        if why is not None:
            why.append("python3-xlib is not installed")
        return None, None
    try:
        d = _open_display(display, env)
    except Exception as e:                              # noqa: BLE001 -- no display: the caller falls back to SIGTERM
        msg = "%s: %s" % (type(e).__name__, e)
        print("edy-rdp-selkies-app-exec: cannot open the display (%s)" % msg, file=sys.stderr)
        if why is not None:
            why.append("the display refused the connection (%s)" % msg)
        return None, None
    try:
        # upstream-patch: selkies/0024
        wm_protocols, wm_delete = d.intern_atom("WM_PROTOCOLS"), d.intern_atom("WM_DELETE_WINDOW")
        marks = {d.intern_atom(n) for n in ("WM_CLASS", "WM_NAME", "_NET_WM_NAME", "WM_PROTOCOLS", "WM_STATE", "_NET_WM_PID")}

        wins = _client_windows(d, X, marks)
        sent = 0
        for w in wins:
            try:
                p = w.get_full_property(wm_protocols, Xatom.ATOM)
                if p is None or wm_delete not in list(p.value):
                    continue
                w.send_event(protocol.event.ClientMessage(window=w, client_type=wm_protocols, data=(32, [wm_delete, X.CurrentTime, 0, 0, 0])),
                             event_mask=X.NoEventMask)
                sent += 1
            except Exception:                           # noqa: BLE001
                pass
        d.flush()
        return len(wins), sent
    finally:
        try:
            d.close()
        except Exception:                               # noqa: BLE001
            pass


class AppRun:
    """The running application of this session: its process group and the commands that act on it (close, force quit, restart).
    A command acts on the instance that is running when it is given: a delayed step (the SIGTERM after a polite close, the SIGKILL
    after a restart) checks the generation first, so it never touches the instance a restart started in between."""

    def __init__(self, ring, x_close=x_close_windows, grace=CLOSE_GRACE, term_grace=TERM_GRACE, now=time.monotonic, env=None):
        self.ring, self.x_close, self.grace, self.term_grace, self.now = ring, x_close, grace, term_grace, now
        self.env = env                                      # the application's environment (DISPLAY, XAUTHORITY) for the polite close
        self.child, self.gen = None, 0
        self.restart_wanted = False
        self.stopping = False
        self.restarts = []
        self.end_reason = None                              # set by the lifecycle watcher (docs/SHIMS.md): why this session ends
        self.on_end = None                                  # callable(reason) run the moment the lifecycle ends the session (before the SIGTERM)
        self.lock = threading.Lock()

    def log(self, text):
        self.ring.add("[edy-rdp] " + text)
        print("edy-rdp-selkies-app-exec: " + text, file=sys.stderr)

    def set_child(self, child):
        with self.lock:
            self.child = child
            self.gen += 1
            return self.gen

    def alive(self, gen=None):
        with self.lock:
            c = self.child
            return c is not None and c.poll() is None and (gen is None or gen == self.gen)

    def _signal_group(self, sig, gen=None):
        with self.lock:
            c = self.child
            if c is None or (gen is not None and gen != self.gen):
                return False
            pgid = c.pid                                    # started with start_new_session: the group id is the pid
        try:
            os.killpg(pgid, sig)
            return True
        except OSError:
            return False

    def _later(self, seconds, fn):
        t = threading.Timer(seconds, fn)
        t.daemon = True
        t.start()
        return t

    def close(self, grace=None):
        grace = self.grace if grace is None else max(1, min(int(grace), 120))
        gen = self.gen
        reason = []
        found, sent = self.x_close(self.env, reason)
        if not sent:
            why = (reason[0] if reason else "python3-xlib or the display is not available") if found is None else (
                "no window answers a close request" if found else "the application has no window yet")
            self.log("close: %s; sent SIGTERM to the application" % why)
            self._signal_group(signal.SIGTERM, gen)
            return {"ok": True, "method": "sigterm", "windows": found or 0,
                    "message": "No window accepted a polite close (%s): the application was sent SIGTERM." % why}

        def fallback():
            if self.alive(gen):
                self.log("close: the application did not close within %d s; sent SIGTERM" % grace)
                self._signal_group(signal.SIGTERM, gen)
        self._later(grace, fallback)
        self.log("close: asked %d window(s) to close" % sent)
        return {"ok": True, "method": "wm_delete", "windows": sent, "grace": grace,
                "message": "Asked %d window(s) to close. If the application does not close in %d s it is sent SIGTERM." % (sent, grace)}

    def kill(self):
        self.log("force quit: SIGKILL to the application's process group")
        ok = self._signal_group(signal.SIGKILL)
        return {"ok": ok, "method": "sigkill", "message": "The application was killed." if ok else "The application is not running."}

    def restart(self):
        with self.lock:
            t = self.now()
            self.restarts = [x for x in self.restarts if t - x < 60]
            if len(self.restarts) >= RESTARTS_PER_MINUTE:
                return {"ok": False, "error": "too-fast", "message": "The application was restarted too often; wait a minute."}
            if self.child is None or self.child.poll() is not None:
                return {"ok": False, "error": "not-running", "message": "The application is not running."}
            self.restarts.append(t)
            self.restart_wanted = True
            gen = self.gen
        self.log("restart: stopping the application, then running it again in this session")
        self._signal_group(signal.SIGTERM, gen)

        def force():
            if self.alive(gen):
                self.log("restart: the application ignored SIGTERM for %d s; sent SIGKILL" % self.term_grace)
                self._signal_group(signal.SIGKILL, gen)
        self._later(self.term_grace, force)
        return {"ok": True, "message": "Restarting the application."}

    def end_for(self, reason):
        """The lifecycle watcher declared the end: never restart, ask the program's group to terminate (SIGTERM, SIGKILL after TERM_GRACE)."""
        with self.lock:
            if self.end_reason:
                return
            self.end_reason, self.stopping = reason, True
            gen = self.gen
        self.log("lifecycle: %s; ending the session" % reason)
        if self.on_end is not None:
            try:
                self.on_end(reason)                         # the pop-out closes now, not when the program has finished exiting
            except Exception:                               # noqa: BLE001
                pass
        self._signal_group(signal.SIGTERM, gen)

        def force():
            if self.alive(gen):
                self.log("lifecycle: the application ignored SIGTERM for %d s; sent SIGKILL" % self.term_grace)
                self._signal_group(signal.SIGKILL, gen)
        self._later(self.term_grace, force)

    def take_restart(self):
        """Called after the program exited: True once if a restart was asked (and the session is not being stopped)."""
        with self.lock:
            r, self.restart_wanted = self.restart_wanted and not self.stopping, False
            return r

    def stop(self, sig):
        """The unit is stopping (SIGTERM/INT/HUP to this launcher): pass the signal on and never restart."""
        with self.lock:
            self.stopping = True
        self._signal_group(sig)


class LifecycleWatcher:
    """end_when of the matching shims (docs/SHIMS.md, lifecycle): last-window-closed / dbus-name-lost. `tick()` is one look at the state;
    the driver thread runs it when the window tracker reports a change (X events) and again when the grace period is up, so there is no
    periodic polling of windows (a D-Bus name has no event here and is looked at every `poll` seconds). The condition must first have been
    seen true (a window appeared, the name had an owner), then false for `grace` seconds in a row: a program that is slow to map its
    window, or shows only a tiny leader window for a while, never ends at once. Returns the reason once, then None. The default
    process-group-exit needs no watcher: the launcher's wait() is it. `count(env, why)` -> windows now or None (unknown)."""

    def __init__(self, run, lifecycle, env, count=None, has_owner=dbus_name_has_owner, now=time.monotonic, poll=1.0):
        self.run, self.lc, self.env, self.has_owner, self.now, self.poll = run, lifecycle, env, has_owner, now, poll
        self.count = count or (lambda env, why: None)
        self.seen, self.gone_since, self.done, self.warned = False, None, False, False
        self.wake = threading.Event()

    def notify(self):
        """The window tracker saw a window open or close."""
        self.wake.set()

    def active(self):
        return self.lc.get("end_when") in ("last-window-closed", "dbus-name-lost")

    def _alive_now(self):
        """True = the program still has what it needs (windows / bus name), False = it lost it, None = cannot tell."""
        if self.lc["end_when"] == "last-window-closed":
            why = []
            n = self.count(self.env, why)
            if n is None and why and not self.warned:
                self.warned = True
                self.run.log("lifecycle: cannot look at the windows (%s); the session ends only when the program exits" % (why[0] if why else "unknown"))
            return None if n is None else n > 0
        return self.has_owner(self.lc["dbus_name"], self.env)

    def tick(self):
        if self.done or not self.run.alive():
            return None
        a = self._alive_now()
        if a is None:
            return None
        t = self.now()
        if a:
            self.seen, self.gone_since = True, None
            return None
        if not self.seen:
            return None
        if self.gone_since is None:
            self.gone_since = t
        if t - self.gone_since >= self.lc.get("grace", 3):
            self.done = True
            reason = self.lc["end_when"]
            self.run.end_for(reason)
            return reason
        return None

    def next_wait(self):
        """Seconds to sleep before the next look: until the grace period is up, forever (an event wakes us) for windows, `poll` for D-Bus."""
        if self.gone_since is not None:
            return max(0.05, self.lc.get("grace", 3) - (self.now() - self.gone_since) + 0.05)
        return None if self.lc["end_when"] == "last-window-closed" else self.poll

    def start(self):
        def loop():
            while not self.done and not self.run.stopping:
                self.tick()
                self.wake.wait(timeout=self.next_wait() if self.next_wait() is not None else 5.0)   # 5 s only so a stop is noticed
                self.wake.clear()
        t = threading.Thread(target=loop, daemon=True)
        t.start()
        return t


def write_end_reason(runtime, app, reason, on_end):
    """Leave the lifecycle reason where the broker looks for it (0600, in the user's runtime directory): '<reason>' or '<reason> keep'."""
    if not runtime or not reason:
        return
    path = CT.end_path(runtime, app)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(reason + (" keep" if on_end == "keep-popout-with-message" else ""))
    except OSError as e:
        print("edy-rdp-selkies-app-exec: cannot record the end reason (%s)" % e, file=sys.stderr)


def make_handler(run, ring, root, max_upload=CT.DEFAULT_MAX_UPLOAD, tracker=None, open_display=None):
    """The control channel's command table. `root` is the working folder every file operation is confined to."""
    def handle(req):
        cmd = req.get("cmd")
        if cmd == "ping":
            return {"ok": True, "gen": run.gen, "restarts": len(run.restarts), "running": run.alive()}
        if cmd == "close":
            return run.close(req.get("grace"))
        if cmd == "kill":
            return run.kill()
        if cmd == "restart":
            return run.restart()
        if cmd == "log":
            return {"ok": True, "lines": ring.tail(req.get("lines") or 200)}
        if cmd == "windows":
            if tracker is None or tracker.ok is not True:
                return {"ok": True, "windows": [], "tracking": False, "message": (tracker.why if tracker is not None else "") or "windows are not tracked"}
            return {"ok": True, "windows": tracker.list(), "tracking": True}
        if cmd in ("win-focus", "win-close"):
            xid = tracker.xid_of(req.get("key")) if tracker is not None else None
            if xid is None:
                return {"ok": False, "error": "gone", "message": "This window was closed."}
            r = (WT.focus_window if cmd == "win-focus" else WT.close_window)(open_display, xid)
            run.log("%s: key=%s -> %s" % (cmd, req.get("key"), "ok" if r.get("ok") else r.get("error")))
            return r
        if cmd == "ls":
            entries, more = CT.list_dir(root, req.get("dir") or "")
            return {"ok": True, "entries": entries, "truncated": more, "dir": req.get("dir") or ""}
        cap = req.get("max")
        cap = max_upload if not isinstance(cap, int) or isinstance(cap, bool) or cap < 1 else min(cap, 8 * 1024 ** 3)
        if cmd == "put":
            data = b"" if req.get("abort") else CT.unb64(req.get("data", ""), CT.CHUNK_UP * 2)
            r = CT.put_chunk(root, req.get("dir") or "", req.get("name"), req.get("id"), req.get("offset"), data, bool(req.get("final")),
                             bool(req.get("overwrite")), cap, abort=bool(req.get("abort")))
            r["ok"] = True
            return r
        if cmd == "get":
            data, total, eof = CT.get_chunk(root, req.get("dir") or "", req.get("name"), req.get("offset", 0), req.get("length", CT.CHUNK_DOWN))
            return {"ok": True, "data": CT.b64(data), "size": total, "eof": eof}
        raise CT.CtlError("bad-command", "unknown command")
    return handle


def pump(stream, ring):
    """Copy the program's output into the ring and on to this launcher's own stderr (the unit's journal)."""
    for raw in iter(stream.readline, b""):
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        ring.add(line)
        try:
            sys.stderr.write(line + "\n")
            sys.stderr.flush()
        except (OSError, ValueError):
            pass


def supervise(run, ring, argv_fn, env, cwd, prof):
    """Run the program, wait for it; when the owner asked for a RESTART run it again (same unit, display, stream and session id),
    otherwise return its exit code (the caller then stops the unit: a normal exit ends the session)."""
    rc = 0
    while True:
        try:
            child = subprocess.Popen(argv_fn(), env=env, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     start_new_session=True)
        except OSError as e:
            print("edy-rdp-selkies-app-exec: cannot run %s: %s" % (prof["command"][0], e), file=sys.stderr)
            return 127
        run.set_child(child)
        t = threading.Thread(target=pump, args=(child.stdout, ring), daemon=True)
        t.start()
        rc = child.wait()
        t.join(timeout=2)
        if run.take_restart():
            try:
                os.killpg(child.pid, signal.SIGKILL)           # what the old instance left behind
            except OSError:
                pass
            ring.add("[edy-rdp] the application exited (%d); running it again" % rc)
            continue
        return rc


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
    env = CT.scrub_env(build_env(prof, schemas, os.environ))
    plan = shim_plan(app, prof, env)                       # the shims: snap-readable cookie copy (XAUTHORITY of the program and the wm), wrapper
    activate_portal_env(env, app)                          # companion: synchronous, before the window manager and the program
    wm, wmdir = start_wm(os.environ.get("EDY_RDP_SELKIES_APP_WM", "selkies"), env)
    if wm is not None:
        time.sleep(0.5)                                    # the window manager owns the screen before the first window maps
    runtime = env.get("XDG_RUNTIME_DIR") or ""
    cwd = workdir(prof)
    ring = CT.LogRing(CT.log_path(runtime, app) if runtime else None)
    run = AppRun(ring, env=env)
    server = None
    if runtime:
        try:
            server = CT.Server(CT.ctl_path(runtime, app), make_handler(run, ring, os.path.realpath(cwd)), CTL_ALLOWED_UIDS).start()
        except OSError as e:
            print("edy-rdp-selkies-app-exec: control channel not available (%s); continuing" % e, file=sys.stderr)
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda s, f: run.stop(s))
    lc = plan.lifecycle
    if runtime:
        try:
            os.unlink(CT.end_path(runtime, app))                # a stale reason of an earlier run
        except OSError:
            pass
    watcher = LifecycleWatcher(run, lc, env)
    tracker = WT.WindowTracker(open_display_for(env), log=run.log, on_change=watcher.notify)
    watcher.count = lambda e, why: (why.append(tracker.why) if tracker.ok is False else None, tracker.count())[1]
    if server is not None:
        server.handler = make_handler(run, ring, os.path.realpath(cwd), tracker=tracker, open_display=open_display_for(env))
    tracker.start()
    if watcher.active():
        watcher.start()
    keep = lc.get("on_end") == "keep-popout-with-message"
    run.on_end = lambda reason: push_ended(app, reason, keep)
    try:
        rc = supervise(run, ring, lambda: build_argv(prof, schemas, LIBEXEC, plan), env, cwd, prof)
        if not run.stopping and not run.end_reason:         # the program ended by itself (a restart never gets here; a unit stop already ended it)
            push_ended(app, "exited", keep)
    finally:
        tracker.stop()
        if server is not None:
            server.stop()
        ring.close()
        if wm is not None:
            wm.terminate()
        if wmdir:
            shutil.rmtree(wmdir, ignore_errors=True)
        plan.cleanup()
    write_end_reason(runtime, app, run.end_reason, lc.get("on_end"))
    stop_unit(app)
    return rc if rc >= 0 else 128 - rc


if __name__ == "__main__":
    sys.exit(main(sys.argv))
