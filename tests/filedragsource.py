"""
A window from which the files given on the command line can be dragged, like from a file
manager. Used by tests/test.py to test dropping files from an other application.
"""
import sys

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk


def main(filenames):
    Gtk.init()
    loop = GLib.MainLoop()
    files = Gdk.FileList.new_from_list([Gio.File.new_for_path(f) for f in filenames])
    source = Gtk.DragSource(actions=Gdk.DragAction.COPY)
    source.connect("prepare", lambda *_args: Gdk.ContentProvider.new_for_value(files))
    label = Gtk.Label(label="Drag me")
    label.add_controller(source)
    window = Gtk.Window(default_width=200, default_height=200, child=label)
    window.connect("close-request", lambda _window: loop.quit())
    window.present()
    loop.run()


if __name__ == "__main__":
    main(sys.argv[1:])
