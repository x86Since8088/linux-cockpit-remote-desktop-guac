#!/usr/bin/env python3
"""Test content for the Firefox harness: a full-screen animation that alternates MOVE and STILL phases (seconds)."""
import os, random, gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, GLib

MOVE, STILL = float(os.environ.get("HX_MOVE", "8")), float(os.environ.get("HX_STILL", "8"))
random.seed(1)
BLOCKS = [(random.random(), random.random(), random.random()) for _ in range(400)]
t0 = GLib.get_monotonic_time()
frozen = [0]

def draw(w, cr):
    t = (GLib.get_monotonic_time() - t0) / 1e6
    if t % (MOVE + STILL) < MOVE:
        frozen[0] = int(t * 30)
    n = frozen[0]
    a = w.get_allocation()
    cr.set_source_rgb(0.1, 0.1, 0.2); cr.paint()
    for i, (r, g, b) in enumerate(BLOCKS):
        cr.set_source_rgb(r, g, b)
        cr.rectangle((i * 97 + n * (3 + i % 7)) % max(a.width, 1), (i * 53 + n * (1 + i % 3)) % max(a.height, 1), 30, 20)
        cr.fill()

win = Gtk.Window(); area = Gtk.DrawingArea(); area.connect("draw", draw); win.add(area)
win.fullscreen(); win.show_all()
GLib.timeout_add(33, lambda: area.queue_draw() or True)
Gtk.main()
