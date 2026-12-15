# SPDX-License-Identifier: BSD-3-Clause
#
# edy_rdp_wintrack -- the WINDOW TRACKER of an application session (design 9.10, docs/APPS.md "Windows").
#
# Runs inside the launcher (edy-rdp-selkies-app-exec), as the run-as user, on the session's own display with the session's own
# XAUTHORITY. It is driven by X EVENTS, it does not poll: SubstructureNotify on the root window (and on every frame a window manager
# put a client into) says when a top-level window was created, mapped, unmapped, reparented or destroyed; PropertyNotify on each
# client says when its title, transient-for, type or state changed. Each such event triggers ONE diff of the viewable client windows
# against what is known (selecting the new windows' events as it goes); the only timer is the 1 s wake-up that lets the thread see the
# stop flag. Selkies' own window manager does not publish _NET_CLIENT_LIST, hence the tracker.
#
# For every window it records a KEY (X window id + a per-session counter: a reused X id is never confused with an old window), title,
# class, pid, type (normal | dialog | menu | tooltip | other), transient-for (the parent's key), and state (fullscreen). Every open,
# close and title change goes to `log` (the launcher puts it into the app log ring, the Logs view). Nothing but title/class/pid/type
# is ever recorded: no window contents.
#
# The same tracker answers the lifecycle's `last-window-closed` (docs/SHIMS.md): `count()` and the `on_change` callback. A window that
# is only a 10x10 leader window counts like any other; the lifecycle's "first window seen" guard is the watcher's, not this module's.
import re
import select
import sys
import threading
import time

KEY_RE = re.compile(r"^w[0-9a-f]{1,8}-[0-9]{1,9}\Z")
TITLE_MAX = 200
CLASS_MAX = 80
_CTRL = re.compile(r"[\x00-\x1f\x7f]")
TYPES = {"_NET_WM_WINDOW_TYPE_DIALOG": "dialog", "_NET_WM_WINDOW_TYPE_NORMAL": "normal", "_NET_WM_WINDOW_TYPE_MENU": "menu",
         "_NET_WM_WINDOW_TYPE_DROPDOWN_MENU": "menu", "_NET_WM_WINDOW_TYPE_POPUP_MENU": "menu", "_NET_WM_WINDOW_TYPE_TOOLTIP": "tooltip",
         "_NET_WM_WINDOW_TYPE_UTILITY": "dialog", "_NET_WM_WINDOW_TYPE_SPLASH": "other", "_NET_WM_WINDOW_TYPE_NOTIFICATION": "other"}


def clean(text, limit):
    """Window-supplied text is untrusted: control characters out, length capped."""
    return _CTRL.sub(" ", str(text or "")).strip()[:limit]


class WindowTracker:
    """The windows of one display. `open_display()` returns a python-xlib Display (injectable for tests)."""

    def __init__(self, open_display, log=None, on_change=None, now=time.time):
        self.open_display, self.log, self.on_change, self.now = open_display, log or (lambda t: None), on_change, now
        self.lock = threading.Lock()
        self.windows = {}                     # xid -> record (see _record)
        self.counter = 0
        self.ever = 0                         # windows ever seen (the lifecycle's first-window guard reads it)
        self.ok = None                        # None = not started, True = watching, False = cannot (reason in .why)
        self.why = ""
        self.stop_flag = threading.Event()
        self.thread = None
        self.ready = threading.Event()

    # -- public ---------------------------------------------------------------------------------------------------------------
    def start(self):
        self.thread = threading.Thread(target=self._run, name="edy-rdp-wintrack", daemon=True)
        self.thread.start()
        return self

    def wait_ready(self, timeout=5):
        return self.ready.wait(timeout)

    def stop(self):
        self.stop_flag.set()

    def count(self):
        """Viewable client windows now, or None when the display cannot be watched."""
        if self.ok is not True:
            return None
        with self.lock:
            return len(self.windows)

    def list(self):
        """[{key, title, class, pid, type, parent, state}] in opening order."""
        with self.lock:
            recs = sorted(self.windows.values(), key=lambda r: r["n"])
            by_xid = {r["xid"]: r["key"] for r in recs}
            return [{"key": r["key"], "title": r["title"], "class": r["class"], "pid": r["pid"], "type": r["type"],
                     "parent": by_xid.get(r["parent_xid"]) if r["parent_xid"] else None, "state": r["state"]} for r in recs]

    def xid_of(self, key):
        if not isinstance(key, str) or not KEY_RE.match(key):
            return None
        with self.lock:
            for r in self.windows.values():
                if r["key"] == key:
                    return r["xid"]
        return None

    # -- the thread -----------------------------------------------------------------------------------------------------------
    def _run(self):
        try:
            from Xlib import X
        except ImportError:
            self.ok, self.why = False, "python3-xlib is not installed"
            self.ready.set()
            return
        try:
            d = self.open_display()
        except Exception as e:                                  # noqa: BLE001 -- no display
            self.ok, self.why = False, "the display refused the connection (%s: %s)" % (type(e).__name__, e)
            self.ready.set()
            return
        try:
            self.d, self.X = d, X
            root = d.screen().root
            root.change_attributes(event_mask=X.SubstructureNotifyMask)
            self._atoms()
            self._rescan()
            self.ok = True
            self.ready.set()
            while not self.stop_flag.is_set():
                # block until an X event (or 1 s: only to notice the stop flag)
                if not d.pending_events():
                    select.select([d.fileno()], [], [], 1.0)
                    if not d.pending_events():
                        continue
                dirty = False
                while d.pending_events():
                    ev = d.next_event()
                    if ev.type in (X.CreateNotify, X.DestroyNotify, X.MapNotify, X.UnmapNotify, X.ReparentNotify):
                        dirty = True
                    elif ev.type == X.PropertyNotify and ev.atom in self.watch:
                        dirty = True
                if dirty:
                    self._rescan()
        except Exception as e:                                   # noqa: BLE001 -- a dead display ends the tracker, never the launcher
            if self.ok is None:
                self.ok, self.why = False, "%s: %s" % (type(e).__name__, e)
            else:
                self.ok, self.why = False, "the display went away (%s)" % type(e).__name__
            self.ready.set()
            if self.on_change:
                self.on_change()
        finally:
            try:
                d.close()
            except Exception:                                    # noqa: BLE001
                pass

    def _atoms(self):
        d = self.d
        self.A = {n: d.intern_atom(n) for n in ("WM_PROTOCOLS", "WM_DELETE_WINDOW", "WM_CLASS", "WM_NAME", "_NET_WM_NAME", "_NET_WM_PID", "WM_STATE",
                                                "WM_TRANSIENT_FOR", "_NET_WM_WINDOW_TYPE", "_NET_WM_STATE", "_NET_WM_STATE_FULLSCREEN")}
        self.type_atoms = {d.intern_atom(n): v for n, v in TYPES.items()}
        self.watch = {self.A[n] for n in ("WM_NAME", "_NET_WM_NAME", "WM_TRANSIENT_FOR", "_NET_WM_WINDOW_TYPE", "_NET_WM_STATE", "WM_CLASS", "_NET_WM_PID")}

    def _clients(self):
        """[(xlib window, parent frame or None)]: the viewable top-level clients, a frame's children too (a window manager may reparent)."""
        X, d, A = self.X, self.d, self.A
        marks = {A["WM_CLASS"], A["WM_NAME"], A["_NET_WM_NAME"], A["WM_PROTOCOLS"], A["WM_STATE"], A["_NET_WM_PID"]}

        def client(w):
            try:
                a = w.get_attributes()
                if a.override_redirect or a.map_state != X.IsViewable:
                    return False
                return bool(marks.intersection(w.list_properties()))
            except Exception:                                    # noqa: BLE001 -- gone
                return False
        out = []
        for c in d.screen().root.query_tree().children:
            if client(c):
                out.append((c, None))
                continue
            try:
                kids = c.query_tree().children
            except Exception:                                    # noqa: BLE001
                continue
            try:                                                 # events of a frame's inside (a client mapped/unmapped in it)
                c.change_attributes(event_mask=X.SubstructureNotifyMask)
            except Exception:                                    # noqa: BLE001
                pass
            out.extend((g, c) for g in kids if client(g))
        return out

    def _prop(self, w, atom, ptype=0):
        try:
            p = w.get_full_property(atom, ptype)
        except Exception:                                        # noqa: BLE001
            return None
        return p.value if p is not None else None

    def _text(self, v):
        if v is None:
            return ""
        return bytes(v).decode("utf-8", "replace") if isinstance(v, (bytes, bytearray)) else str(v)

    def _record(self, w):
        A = self.A
        title = self._text(self._prop(w, A["_NET_WM_NAME"])) or self._text(self._prop(w, A["WM_NAME"]))
        cls = self._prop(w, A["WM_CLASS"])
        parts = [x for x in self._text(cls).split("\0") if x]
        pid = self._prop(w, A["_NET_WM_PID"])
        tf = self._prop(w, A["WM_TRANSIENT_FOR"])
        typ = self._prop(w, A["_NET_WM_WINDOW_TYPE"])
        wtype = "normal"
        if typ is not None:
            for a in list(typ):
                if a in self.type_atoms:
                    wtype = self.type_atoms[a]
                    break
        parent = int(tf[0]) if tf is not None and len(tf) else 0
        if parent and wtype == "normal":
            wtype = "dialog"
        st = self._prop(w, A["_NET_WM_STATE"])
        state = "fullscreen" if st is not None and A["_NET_WM_STATE_FULLSCREEN"] in list(st) else "normal"
        return {"title": clean(title, TITLE_MAX), "class": clean(parts[1] if len(parts) > 1 else (parts[0] if parts else ""), CLASS_MAX),
                "pid": int(pid[0]) if pid is not None and len(pid) else None, "type": wtype, "parent_xid": parent, "state": state}

    def _rescan(self):
        """One diff of the viewable client windows against the known ones; logs opens, closes and title changes."""
        X = self.X
        seen = {}
        for w, _frame in self._clients():
            seen[w.id] = w
        opened, closed, retitled = [], [], []
        with self.lock:
            for xid in [x for x in self.windows if x not in seen]:
                closed.append(self.windows.pop(xid))
            for xid, w in sorted(seen.items()):
                rec = self._record(w)
                old = self.windows.get(xid)
                if old is None:
                    self.counter += 1
                    self.ever += 1
                    rec.update(xid=xid, n=self.counter, key="w%x-%d" % (xid, self.counter))
                    self.windows[xid] = rec
                    opened.append(dict(rec))
                    try:                                         # title / type / transient / state changes of this client
                        w.change_attributes(event_mask=X.PropertyChangeMask)
                    except Exception:                            # noqa: BLE001
                        pass
                else:
                    if rec["title"] != old["title"]:
                        retitled.append((old["key"], old["title"], rec["title"]))
                    old.update(rec)
        for r in opened:
            self.log("window opened: key=%s class=%s pid=%s type=%s title=%s" % (r["key"], r["class"] or "-", r["pid"] or "-", r["type"], r["title"]))
        for r in closed:
            self.log("window closed: key=%s class=%s title=%s" % (r["key"], r["class"] or "-", r["title"]))
        for key, _o, new in retitled:
            self.log("window title: key=%s title=%s" % (key, new))
        if (opened or closed) and self.on_change:
            self.on_change()


# -- window commands (their own short display connection, like x_close_windows) --------------------------------------------------
def _with_window(open_display, xid, fn):
    try:
        from Xlib import X
    except ImportError:
        return {"ok": False, "error": "unavailable", "message": "python3-xlib is not installed"}
    try:
        d = open_display()
    except Exception as e:                                       # noqa: BLE001
        return {"ok": False, "error": "unavailable", "message": "the display refused the connection (%s)" % type(e).__name__}
    try:
        w = d.create_resource_object("window", xid)
        r = fn(d, X, w)
        d.sync()
        return r
    except Exception as e:                                       # noqa: BLE001 -- the window went away
        return {"ok": False, "error": "gone", "message": "the window is gone (%s)" % type(e).__name__}
    finally:
        try:
            d.close()
        except Exception:                                        # noqa: BLE001
            pass


def focus_window(open_display, xid):
    """Focus and raise one client window: _NET_ACTIVE_WINDOW to the root (a window manager that honours it), then XRaiseWindow and
    SetInputFocus on the client itself (Selkies' own manager may not)."""
    def go(d, X, w):
        from Xlib import protocol
        root = d.screen().root
        ev = protocol.event.ClientMessage(window=w, client_type=d.intern_atom("_NET_ACTIVE_WINDOW"), data=(32, [1, X.CurrentTime, 0, 0, 0]))
        root.send_event(ev, event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)
        w.configure(stack_mode=X.Above)
        w.set_input_focus(X.RevertToParent, X.CurrentTime)
        return {"ok": True}
    return _with_window(open_display, xid, go)


def close_window(open_display, xid):
    """Politely close one window (WM_DELETE_WINDOW); a window that does not take part in the protocol is refused, not killed."""
    def go(d, X, w):
        from Xlib import Xatom, protocol
        wp, wd = d.intern_atom("WM_PROTOCOLS"), d.intern_atom("WM_DELETE_WINDOW")
        p = w.get_full_property(wp, Xatom.ATOM)
        if p is None or wd not in list(p.value):
            return {"ok": False, "error": "no-polite-close", "message": "This window cannot be asked to close; use Close app."}
        w.send_event(protocol.event.ClientMessage(window=w, client_type=wp, data=(32, [wd, X.CurrentTime, 0, 0, 0])), event_mask=X.NoEventMask)
        return {"ok": True}
    return _with_window(open_display, xid, go)
