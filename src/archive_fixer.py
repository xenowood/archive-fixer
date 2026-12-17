#!/usr/bin/env python3
"""Archive Fixer: GTK 4 interface."""
import os
import shutil
import time
import sys
import threading

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, GObject, Gtk, Pango  # noqa: E402

import archive_fixer_core as core  # noqa: E402

CSS = """
.status-ok { color: #26a269; font-weight: bold; }
.status-unverified { color: #c88800; font-weight: bold; }
.status-damaged, .status-missing { color: #e01b24; font-weight: bold; }
.banner { padding: 10px 14px; border-radius: 8px; background: alpha(currentColor, 0.07); }
.banner.good { background: alpha(#26a269, 0.16); }
.banner.bad { background: alpha(#e5a50a, 0.20); }
"""

STATUS_TEXT = {core.OK: "OK", core.UNVERIFIED: "Unverified",
               core.DAMAGED: "Damaged", core.MISSING: "Lost"}
KIND_TEXT = {"zip": "ZIP", "rar": "RAR", "7z": "7-Zip", "tar.gz": "TAR.GZ", "gz": "GZIP"}
ARCHIVE_PATTERNS = ["*.zip", "*.rar", "*.7z", "*.7zip", "*.tgz", "*.gz", "*.001",
                    "*.z01", "*.r00", "*.aa", "*.partaa"]


def human_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def printable(text):
    """File names may contain bytes that are not valid UTF-8."""
    return text.encode("utf-8", "replace").decode("utf-8")


class Row(GObject.Object):
    def __init__(self, entry):
        super().__init__()
        self.entry = entry


class AboutWindow(Gtk.Window):
    def __init__(self, parent):
        super().__init__(title=f"About {core.APP_NAME}", transient_for=parent, modal=True,
                         default_width=480, default_height=460)
        stack = Gtk.Stack(vexpand=True)
        stack.add_titled(self._about_page(), "about", "About")
        stack.add_titled(self._license_page(), "license", "License")
        header = Gtk.HeaderBar()
        header.set_title_widget(Gtk.StackSwitcher(stack=stack))
        self.set_titlebar(header)
        self.set_child(stack)

    def _about_page(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, valign=Gtk.Align.CENTER,
                      margin_start=24, margin_end=24)
        icon = Gtk.Image.new_from_icon_name(core.APP_ID)
        icon.set_pixel_size(96)
        name = Gtk.Label()
        name.set_markup(f'<span size="x-large" weight="bold">{core.APP_NAME}</span>')
        box.append(icon)
        box.append(name)
        box.append(Gtk.Label(label=f"Version {core.__version__}"))
        box.append(Gtk.Label(label=core.COMMENTS, wrap=True, max_width_chars=46,
                             justify=Gtk.Justification.CENTER))
        link = Gtk.LinkButton.new_with_label(core.REPO_URL, core.REPO_URL.replace("https://", ""))
        box.append(link)
        box.append(Gtk.Label(label=core.COPYRIGHT))
        legal = Gtk.Label(label="Released under the MIT License.\nThis program comes with no warranty.",
                          justify=Gtk.Justification.CENTER)
        legal.add_css_class("dim-label")
        box.append(legal)
        return box

    def _license_page(self):
        label = Gtk.Label(label=core.LICENSE_TEXT, wrap=True, selectable=True, xalign=0, yalign=0,
                          margin_top=12, margin_bottom=12, margin_start=16, margin_end=16)
        return Gtk.ScrolledWindow(child=label)


class Window(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title=core.APP_NAME, default_width=860, default_height=760)
        self.path = None          # what is analysed; a link if the parts lie in several folders
        self.sources = []         # the files the user selected
        self.staging = None
        self.report = None
        self.checked = False
        self.output_root = None
        self.last_output = None
        self.job = None
        self.debug_log = []

        header = Gtk.HeaderBar()
        self.open_button = Gtk.Button(label="Open archive\u2026")
        self.open_button.connect("clicked", lambda _b: self.choose_files())
        header.pack_start(self.open_button)
        about = Gtk.Button(label="About")
        about.connect("clicked", lambda _b: AboutWindow(self).present())
        header.pack_end(about)
        self.set_titlebar(header)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin_top=12,
                       margin_bottom=12, margin_start=12, margin_end=12)
        self.set_child(root)

        grid = Gtk.Grid(row_spacing=8, column_spacing=10)
        for row, text in enumerate(("Archive", "Password", "Extract to")):
            label = Gtk.Label(label=text, xalign=0)
            label.add_css_class("dim-label")
            grid.attach(label, 0, row, 1, 1)
        self.file_label = Gtk.Label(label="No archive opened. Open one or drop it on this window.",
                                    xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.MIDDLE)
        grid.attach(self.file_label, 1, 0, 1, 1)
        self.add_button = Gtk.Button(label="Add parts\u2026", sensitive=False)
        self.add_button.connect("clicked", lambda _b: self.choose_files(add=True))
        grid.attach(self.add_button, 2, 0, 1, 1)
        self.password = Gtk.PasswordEntry(show_peek_icon=True, hexpand=True,
                                          placeholder_text="Only for encrypted archives")
        self.password.connect("activate", lambda _e: self.check_archive())
        grid.attach(self.password, 1, 1, 1, 1)
        self.check_button = Gtk.Button(label="Check all parts")
        self.check_button.connect("clicked", lambda _b: self.check_archive())
        grid.attach(self.check_button, 2, 1, 1, 1)
        self.output_label = Gtk.Label(label="Next to the archive", xalign=0, hexpand=True,
                                      ellipsize=Pango.EllipsizeMode.MIDDLE)
        grid.attach(self.output_label, 1, 2, 1, 1)
        self.output_button = Gtk.Button(label="Choose folder\u2026")
        self.output_button.connect("clicked", lambda _b: self.choose_output())
        grid.attach(self.output_button, 2, 2, 1, 1)
        root.append(grid)

        self.part_store = Gio.ListStore(item_type=Row)
        parts_view = Gtk.ColumnView(model=Gtk.NoSelection(model=self.part_store))
        parts_view.append_column(self._column("Part", lambda lb, e: lb.set_text(printable(e.name)), expand=True))
        parts_view.append_column(self._column("Size", lambda lb, e: lb.set_text(human_size(e.size) if e.size >= 0 else ""),
                                              width=90, xalign=1))
        parts_view.append_column(self._column("State", self._bind_part_state, width=110))
        parts_view.append_column(self._column("Folder", lambda lb, e: lb.set_text(printable(e.note)), expand=True))
        self.parts = Gtk.Frame(child=Gtk.ScrolledWindow(child=parts_view, propagate_natural_height=True,
                                                       max_content_height=240, min_content_height=60),
                               visible=False)
        root.append(self.parts)

        self.banner = Gtk.Label(xalign=0, wrap=True, selectable=True)
        self.banner.add_css_class("banner")
        root.append(self.banner)

        self.store = Gio.ListStore(item_type=Row)
        view = Gtk.ColumnView(model=Gtk.NoSelection(model=self.store))
        view.append_column(self._column("Status", self._bind_status, width=110))
        view.append_column(self._column("File", lambda lb, e: lb.set_text(printable(e.name)), expand=True))
        view.append_column(self._column("Size", lambda lb, e: lb.set_text(human_size(e.size)),
                                        width=90, xalign=1))
        view.append_column(self._column("Details", lambda lb, e: lb.set_text(printable(e.note)), expand=True))
        scroller = Gtk.ScrolledWindow(child=view, vexpand=True, has_frame=True, min_content_height=150)
        root.append(scroller)

        self.debug_view = Gtk.TextView(editable=False, cursor_visible=False, monospace=True,
                                       wrap_mode=Gtk.WrapMode.WORD_CHAR, top_margin=6, bottom_margin=6,
                                       left_margin=8, right_margin=8)
        debug_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        debug_box.append(Gtk.ScrolledWindow(child=self.debug_view, min_content_height=130, has_frame=True))
        debug_bar = Gtk.Box(spacing=8)
        self.debug_hint = Gtk.Label(
            label="Contains file names and folder paths. Never the password or file contents.",
            xalign=0, hexpand=True, wrap=True)
        self.debug_hint.add_css_class("dim-label")
        debug_bar.append(self.debug_hint)
        clear = Gtk.Button(label="Clear log")
        clear.connect("clicked", lambda _b: self._clear_debug())
        debug_bar.append(clear)
        copy = Gtk.Button(label="Copy to clipboard")
        copy.connect("clicked", lambda _b: self.copy_debug())
        debug_bar.append(copy)
        debug_box.append(debug_bar)
        self.debug = Gtk.Expander(label="Debug info", child=debug_box)
        self.debug.connect("notify::expanded", lambda *_a: self.refresh_debug())
        root.append(self.debug)

        bar = Gtk.Box(spacing=10)
        self.spinner = Gtk.Spinner()
        bar.append(self.spinner)
        self.status = Gtk.Label(xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.MIDDLE)
        bar.append(self.status)
        self.cancel_button = Gtk.Button(label="Cancel", visible=False)
        self.cancel_button.connect("clicked", lambda _b: self.job and self.job.cancel())
        bar.append(self.cancel_button)
        self.folder_button = Gtk.Button(label="Open result folder", visible=False)
        self.folder_button.connect("clicked", lambda _b: self.open_result())
        bar.append(self.folder_button)
        self.keep_damaged = Gtk.CheckButton(
            label="Keep damaged files", active=True,
            tooltip_text="Files that fail their checksum are kept in the folder \u201cdamaged\u201d, "
                        "also when the repair fails. Switch off to keep only verified files.")
        bar.append(self.keep_damaged)
        self.go_button = Gtk.Button(label="Extract", sensitive=False)
        self.go_button.add_css_class("suggested-action")
        self.go_button.connect("clicked", lambda _b: self.extract())
        bar.append(self.go_button)
        root.append(bar)

        drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        drop.connect("drop", self._on_drop)
        self.add_controller(drop)
        self.connect("close-request", self._on_close)

        missing = core.missing_tools()
        self.set_banner("\n".join(["Some formats or repairs are unavailable:"] + missing) if missing else
                        "Open a ZIP, RAR, 7-Zip, TAR.GZ, TGZ or GZ file. For a split archive, "
                        "select all of its parts.", "bad" if missing else None)

    # ------------------------------------------------------------ widgets
    def _column(self, title, bind, width=-1, expand=False, xalign=0):
        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", lambda _f, item: item.set_child(
            Gtk.Label(xalign=xalign, ellipsize=Pango.EllipsizeMode.MIDDLE)))

        def on_bind(_f, item):
            label = item.get_child()
            bind(label, item.get_item().entry)
            label.set_tooltip_text(label.get_text() or None)

        factory.connect("bind", on_bind)
        column = Gtk.ColumnViewColumn(title=title, factory=factory, expand=expand, resizable=True)
        column.set_fixed_width(width)
        return column

    def _bind_status(self, label, entry):
        label.set_text(STATUS_TEXT[entry.status])
        for status in STATUS_TEXT:
            label.remove_css_class("status-" + status)
        label.add_css_class("status-" + entry.status)

    def _bind_part_state(self, label, entry):
        pending = entry.status == core.UNVERIFIED and self.checked is not True
        label.set_text("Waiting" if pending and entry.size >= 0 else STATUS_TEXT[entry.status])
        for status in STATUS_TEXT:
            label.remove_css_class("status-" + status)
        label.add_css_class("status-" + entry.status)

    def _show_selected(self):
        """Show the selected parts at once, before any check, so they are visible even if the
        check stops at a password prompt."""
        self.checked = False
        try:
            self.show_parts(core.open_set(self.path))
        except (core.ArchiveError, OSError):
            self.show_parts(None)

    def set_banner(self, text, tone=None):
        for name in ("good", "bad"):
            self.banner.remove_css_class(name)
        if tone:
            self.banner.add_css_class(tone)
        self.banner.set_text(printable(text))

    def show_entries(self, entries):
        self.store.splice(0, self.store.get_n_items(), [Row(e) for e in entries])

    # ------------------------------------------------------------ choosing
    def choose_files(self, add=False):
        archives = Gtk.FileFilter(name="Archives and archive parts")
        for pattern in ARCHIVE_PATTERNS:
            archives.add_suffix(pattern[2:])
        everything = Gtk.FileFilter(name="All files")
        everything.add_pattern("*")
        filters = Gio.ListStore(item_type=Gtk.FileFilter)
        filters.append(archives)
        filters.append(everything)
        title = "Add parts" if add else "Open archive (select all parts)"
        dialog = Gtk.FileDialog(title=title, filters=filters)
        if add and self.sources:
            dialog.set_initial_folder(Gio.File.new_for_path(os.path.dirname(self.sources[0])))

        def done(dlg, result):
            try:
                files = dlg.open_multiple_finish(result)
            except GLib.Error:
                return
            self.load([f.get_path() for f in files], add)

        dialog.open_multiple(self, None, done)

    def choose_output(self):
        dialog = Gtk.FileDialog(title="Extract to")

        def done(dlg, result):
            try:
                folder = dlg.select_folder_finish(result)
            except GLib.Error:
                return
            if folder.get_path():
                self.output_root = folder.get_path()
                self.output_label.set_text(printable(self.output_root))

        dialog.select_folder(self, None, done)

    def _on_drop(self, _target, value, _x, _y):
        files = value.get_files()
        if files and not self.job:
            self.load([f.get_path() for f in files])
            return True
        return False

    def load(self, paths, add=False):
        """Open the selected files, or add them to the parts already selected."""
        if self.job or not paths:
            return
        if not all(paths):
            self.set_banner("Only local files can be opened.", "bad")
            return
        sources = (self.sources if add else []) + list(paths)
        try:
            path, staging = core.collect_parts(sources)
        except (core.ArchiveError, OSError) as err:
            self.set_banner(str(err), "bad")
            return
        self._drop_staging()
        self.sources, self.path, self.staging = sources, path, staging
        self.add_button.set_sensitive(True)
        self.check_archive()

    def _drop_staging(self):
        if self.staging:
            shutil.rmtree(self.staging, ignore_errors=True)    # removes the links only
            self.staging = None

    def show_parts(self, arc=None, report=None):
        """List every part: found ones with their state, missing ones marked."""
        if not arc:
            self.parts.set_visible(False)
            self.part_store.remove_all()
            return
        rows = []
        for part in arc.parts:
            name = os.path.basename(part)
            if report is None:
                status = core.UNVERIFIED
            elif any(name in p and not p.startswith("Missing part") for p in report.problems):
                status = core.DAMAGED
            else:
                status = core.OK if report.healthy else core.UNVERIFIED
            rows.append(Row(core.Entry(name, os.path.getsize(part), status,
                                       os.path.dirname(os.path.realpath(part)))))
        rows += [Row(core.Entry(m, -1, core.MISSING, "not found")) for m in arc.missing]
        self.part_store.splice(0, self.part_store.get_n_items(), rows)
        self.parts.set_visible(True)

    # ------------------------------------------------------------ work
    def run_job(self, text, work, done):
        """Run work(job) in a thread; done(result) is called on the main loop."""
        job = self.job = core.Job(lambda msg: GLib.idle_add(self._progress, job, msg))
        self.debug_log.append(f"\n===== {text} \u2013 {time.strftime('%H:%M:%S')} =====")
        self._busy(True)
        self.status.set_text(text)

        def thread():
            try:
                result, error = work(job), None
            except Exception as err:          # shown to the user below
                result, error = None, err
            GLib.idle_add(finish, result, error)

        def finish(result, error):
            self.job = None
            self.debug_log += job.log
            if error is not None:
                self.debug_log.append(f"Stopped: {type(error).__name__}: {error}")
            self.refresh_debug()
            self._busy(False)
            self.status.set_text("")
            if error is None:
                done(result)
            elif isinstance(error, core.PasswordNeeded):
                self.set_banner(str(error) + " The password is applied to all parts.", "bad")
                self.password.grab_focus()
            elif isinstance(error, core.Cancelled):
                self.status.set_text("Cancelled")
            else:
                self.set_banner(str(error) or type(error).__name__, "bad")
            return False

        threading.Thread(target=thread, daemon=True).start()

    def _progress(self, job, message):
        if job is self.job:
            self.status.set_text(printable(message))
        return False

    def _busy(self, busy):
        self.spinner.set_spinning(busy)
        self.cancel_button.set_visible(busy)
        for widget in (self.open_button, self.check_button, self.output_button, self.password):
            widget.set_sensitive(not busy)
        self.add_button.set_sensitive(not busy and bool(self.sources))
        self.go_button.set_sensitive(not busy and self.report is not None)

    def check_archive(self):
        if not self.path or self.job:
            return
        path, password = self.path, self.password.get_text()
        self.report = None
        self.folder_button.set_visible(False)
        self.show_entries([])
        self._show_selected()
        self.file_label.set_text(printable(self.sources[0]))
        self.set_banner("Checking\u2026")
        self.run_job("Checking the archive", lambda job: core.analyze(path, password, job), self._checked)

    def _checked(self, report):
        self.report = report
        self.checked = True
        arc = report.archive
        size = sum(os.path.getsize(p) for p in arc.parts)
        info = [KIND_TEXT[arc.kind], human_size(size)]
        if len(arc.parts) > 1 or arc.missing:
            info.append(f"{len(arc.parts)} parts")
        if report.has_par2:
            info.append("PAR2 recovery files found")
        self.file_label.set_text(printable(f"{os.path.basename(arc.first)}  ({', '.join(info)})"))
        self.file_label.set_tooltip_text(printable(os.path.realpath(arc.first)))
        self.show_parts(arc, report)
        self.show_entries(report.entries)
        if report.healthy:
            self.set_banner(f"No errors found. {len(report.entries)} file(s) ready to extract.", "good")
            self.go_button.set_label("Extract")
        else:
            shown = report.problems[:6]
            more = len(report.problems) - len(shown)
            text = "Errors found:\n" + "\n".join("\u2022 " + p for p in shown)
            if more > 0:
                text += f"\n\u2022 and {more} more"
            self.set_banner(text, "bad")
            self.go_button.set_label("Repair and extract")
        self.go_button.set_sensitive(True)

    def _default_output(self):
        folder = os.path.dirname(os.path.abspath(self.sources[0]))
        if os.access(folder, os.W_OK):
            return folder
        return GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD) or GLib.get_home_dir()

    def extract(self):
        if not self.report:
            return
        path, password = self.path, self.password.get_text()
        out = self.output_root or self._default_output()
        keep = self.keep_damaged.get_active()
        self.folder_button.set_visible(False)
        self.run_job("Working", lambda job: core.recover(path, out, password, job, keep),
                     self._extracted)

    def _extracted(self, result):
        self.last_output = result.output_dir
        self.show_entries(result.entries)
        clean = result.count(core.OK) == len(result.entries) and not result.notes
        lines = [f"Done: {result.summary()}.", f"Saved to {result.output_dir}"]
        lines += ["\u2022 " + note for note in result.notes[-6:]]
        if result.repaired_archives:
            lines.append("A repaired copy of the archive is in the folder \u201crepaired-archive\u201d. "
                         "Your original was not changed.")
        if result.failed:
            lines[0] = "The repair failed. The damaged files that could be read were kept."
            lines.append("They are in the folder \u201cdamaged\u201d. Open Debug info to see what happened.")
        if not clean:
            lines.append("Details are in REPORT.txt.")
        self.set_banner("\n".join(lines),
                        "good" if result.count(core.OK) == len(result.entries) and not result.failed else "bad")
        self.folder_button.set_visible(True)

    def debug_text(self):
        extra = [f"Selected files: {len(self.sources)}",
                 f"Password: {'entered' if self.password.get_text() else 'not entered'}",
                 f"Keep damaged files: {self.keep_damaged.get_active()}"]
        extra += [f"  {printable(p)}" for p in self.sources[:30]]
        lines = [core.debug_header(extra)]
        if self.report:
            arc = self.report.archive
            lines.append(f"\nArchive: {arc.kind}, layout {arc.layout}, {len(arc.parts)} part(s) found"
                         + (f", missing: {', '.join(arc.missing)}" if arc.missing else ""))
            for part in arc.parts:
                lines.append(f"  {printable(os.path.realpath(part))}  {os.path.getsize(part)} bytes")
            lines.append("Problems: " + ("none" if not self.report.problems else ""))
            lines += [f"  - {printable(p)}" for p in self.report.problems]
            lines.append("Files:")
            lines += [f"  [{e.status}] {printable(e.name)} {e.size} bytes" + (f" ({printable(e.note)})" if e.note else "")
                      for e in self.report.entries[:200]]
        lines += self.debug_log
        return "\n".join(lines)

    def refresh_debug(self):
        if self.debug.get_expanded():
            self.debug_view.get_buffer().set_text(self.debug_text())

    def copy_debug(self):
        self.get_clipboard().set(self.debug_text())
        self.status.set_text("Debug info copied to the clipboard")

    def _clear_debug(self):
        self.debug_log.clear()
        self.refresh_debug()

    def open_result(self):
        try:
            Gio.AppInfo.launch_default_for_uri(Gio.File.new_for_path(self.last_output).get_uri(), None)
        except GLib.Error as err:
            self.status.set_text(f"Could not open the folder: {err.message}")

    def _on_close(self, _window):
        if self.job:
            self.job.cancel()
        self._drop_staging()
        return False


class App(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=core.APP_ID, flags=Gio.ApplicationFlags.HANDLES_OPEN)

    def do_startup(self):
        Gtk.Application.do_startup(self)
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS, -1)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), provider,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        # Lets the icon show up when the program is run from the source folder.
        icons = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "icons")
        if os.path.isdir(icons):
            Gtk.IconTheme.get_for_display(Gdk.Display.get_default()).add_search_path(icons)

    def _window(self):
        window = self.get_active_window() or Window(self)
        window.present()
        return window

    def do_activate(self):
        self._window()

    def do_open(self, files, _n, _hint):
        self._window().load([f.get_path() for f in files])


if __name__ == "__main__":
    sys.exit(App().run(sys.argv))
