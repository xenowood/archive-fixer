"""Drive the real window on a display and save pictures of it.

Usage: python3 tools/capture.py ARCHIVE [MORE_PARTS...] OUTDIR
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import archive_fixer as ui  # noqa: E402
from gi.repository import GLib, Gtk  # noqa: E402

*archives, outdir = sys.argv[1:]
app = ui.App()
app.set_application_id(ui.core.APP_ID + ".Capture")


def snapshot(window, name):
    paintable = Gtk.WidgetPaintable.new(window)
    width, height = window.get_width(), window.get_height()
    snap = Gtk.Snapshot()
    paintable.snapshot(snap, width, height)
    node = snap.to_node()
    window.get_native().get_renderer().render_texture(node, None).save_to_png(os.path.join(outdir, name))
    print("saved", name, width, height)


def steps():
    window = app.get_active_window()
    window.load(archives)
    yield
    snapshot(window, "checked.png")
    window.output_root = tempfile.mkdtemp()
    window.extract()
    yield
    snapshot(window, "extracted.png")
    about = ui.AboutWindow(window)
    about.present()
    yield
    snapshot(about, "about.png")
    app.quit()


def on_activate(_app):
    sequence = steps()

    def tick():
        window = app.get_active_window()
        if getattr(window, "job", None):
            return True
        return next(sequence, StopIteration) is None

    GLib.timeout_add(900, tick)


app.connect_after("activate", on_activate)
sys.exit(app.run([]))
