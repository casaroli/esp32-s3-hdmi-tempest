# SPDX-License-Identifier: GPL-3.0-only
"""python3 show_linux.py <picture.png> <seconds>   Full-screen picture on the external monitor (GNOME, GTK 4), closes by itself."""
import sys, gi
gi.require_version("Gtk", "4.0"); gi.require_version("Gdk", "4.0")
from gi.repository import Gtk, Gdk, GLib
def start(app):
    mons = Gdk.Display.get_default().get_monitors()
    m = next((x for x in mons if x.get_connector() == "DP-1"), None)
    if m is None: print("no external monitor"); app.quit(); return
    w = Gtk.ApplicationWindow(application=app, decorated=False)
    p = Gtk.Picture.new_for_filename(sys.argv[1]); p.set_can_shrink(True); w.set_child(p)
    css = Gtk.CssProvider(); css.load_from_data(b"window{background:#000;}")
    Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), css, 800)
    w.set_cursor(Gdk.Cursor.new_from_name("none")); w.fullscreen_on_monitor(m); w.present()
    GLib.timeout_add(1500, lambda: print(f"shown {w.get_width()}x{w.get_height()} fullscreen={w.is_fullscreen()} scale={w.get_scale_factor()}", flush=True))
    GLib.timeout_add(int(float(sys.argv[2]) * 1000), app.quit)
a = Gtk.Application(application_id=None); a.connect("activate", start); a.run([])
