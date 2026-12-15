# SPDX-License-Identifier: BSD-3-Clause
# Test helper for tests/selkies-popout/harness.js: set ("set TEXT|- [ms]", "-" = TEXT from stdin, holds the selection for ms) or get
# ("get") the CLIPBOARD of the X display in $DISPLAY. Needs GDK_BACKEND=x11 and the display's XAUTHORITY.
import sys, gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, Gdk, GLib
cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
if sys.argv[1] == "set":
    text = sys.stdin.buffer.read().decode("utf-8") if sys.argv[2] == "-" else sys.argv[2]
    cb.set_text(text, -1); cb.store()
    GLib.timeout_add(int(sys.argv[3]) if len(sys.argv) > 3 else 5000, Gtk.main_quit); Gtk.main()
else:
    print(cb.wait_for_text() or "", end="")
