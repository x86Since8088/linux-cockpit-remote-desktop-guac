import sys, gi
gi.require_version("Gtk", "3.0"); from gi.repository import Gtk, Gdk, GLib
cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
if sys.argv[1] == "set":
    t = sys.argv[2]
    if t.startswith("@big"): t = ("ÄÖü-big-" + "x" * 90 + "\n") * int(t[4:])
    cb.set_text(t, -1); cb.store(); GLib.timeout_add_seconds(int(sys.argv[3]) if len(sys.argv) > 3 else 90, Gtk.main_quit); Gtk.main()
else:
    t = cb.wait_for_text(); print("CLIP=" + (("len%d:" % len(t) + t[:40]) if t else "None"))
