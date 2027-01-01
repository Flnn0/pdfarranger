"""
In-process tests of the user interface code.

tests/test.py drives the application from the outside like a user would do. The tests of this
file call the code directly, for what can not be reached that way: error handling and the code
which only runs on other platforms (the Win32 API is replaced by mocks).

A display is required. Example of how to run the tests offscreen:
xvfb-run -a python3 -m unittest -v -f tests.test_ui
"""

import contextlib
import ctypes
import os
import runpy
import shutil
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp()
# Must be set before GTK and the configuration are loaded
os.environ["APPDATA"] = TMP
os.environ["GTK_A11Y"] = "none"

from pdfarranger import core, exporter, pageutils
from pdfarranger import pdfarranger as pa
from pdfarranger.iconview import CellRendererImage
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk


def tearDownModule():
    shutil.rmtree(TMP)


def process_events(condition=None, timeout=10):
    """Run the main loop until condition is true, or until there are no more pending events"""
    context = GLib.MainContext.default()
    if condition is None:
        while context.iteration(False):
            pass
        return
    expired = []
    timeout_id = GLib.timeout_add_seconds(timeout, lambda: expired.append(True))
    while not condition():
        context.iteration(True)
        if expired:
            raise AssertionError("Timeout")
    GLib.source_remove(timeout_id)


def windows(module):
    """Make a module believe that it runs on Windows. os.name itself is not changed because
    PyGObject and the standard library also use it."""
    return mock.patch.object(module, "os", types.SimpleNamespace(**{**vars(os), "name": "nt"}))


@contextlib.contextmanager
def answer_dialog(answer):
    """Call answer(dialog) once the next modal dialog is shown"""
    shown = []

    def poll():
        for w in Gtk.Window.list_toplevels():
            if isinstance(w, Gtk.Dialog) and w.get_mapped():
                shown.append(w)
                answer(w)
                return False
        return True

    source = GLib.timeout_add(20, poll)
    try:
        yield shown
    finally:
        if not shown:
            GLib.source_remove(source)
    if not shown:
        raise AssertionError("No dialog was shown")


class AppTest(unittest.TestCase):
    """Base class which runs PdfArranger in the process of the tests"""

    @classmethod
    def setUpClass(cls):
        with mock.patch("multiprocessing.set_start_method"):
            cls.app = pa.PdfArranger()
        cls.app.config.set_content_loss_warning(False)
        cls.addClassCleanup(cls._close)
        with mock.patch.multiple(pa, basedir=ROOT, sharedir=ROOT):
            cls._activate()

    @classmethod
    def _activate(cls):
        # Each instance exports its objects on D-Bus at a path which depends on its id. Without
        # different ids the second instance in the same process can not be registered.
        cls.app.set_application_id("{}.{}".format(cls.app.get_application_id(), cls.__name__))
        cls.app.register(None)
        with contextlib.ExitStack() as stack:
            if GObject.signal_lookup("update_thumbnail", core.PDFRenderer):
                # Already created by the application of an other test class
                stack.enter_context(mock.patch.object(pa.GObject, "signal_new"))
            cls.app.activate()
        # PyGObject only prints the exceptions raised by do_activate()
        assert cls.app.popup is not None, "do_activate() failed"
        process_events(lambda: cls.app.window.get_mapped() and cls.app.iconview.get_width() > 1)

    @classmethod
    def _close(cls):
        if cls.app.window is not None:
            cls.app.close_application()
            cls.app.window.destroy()
        process_events()

    def _load(self, *filenames):
        """Replace the pages with those of some files"""
        self.app.quit_rendering()
        self.app.model.clear()
        adder = core.PageAdder(self.app)
        for f in filenames:
            adder.addpages(os.path.join(ROOT, "tests", f))
        adder.commit(select_added=False, add_to_undomanager=True)
        process_events(lambda: all(row[0].thumbnail for row in self.app.model))

    def _page_numbers(self):
        return [row[0].npage for row in self.app.model]


class PosixAppTest(AppTest):
    @classmethod
    def _activate(cls):
        cls.app.config.set_maximized(True)
        with mock.patch.object(Gtk.ApplicationWindow, "maximize") as maximize:
            super()._activate()
        cls.maximize = maximize

    def test_start_maximized(self):
        self.maximize.assert_called_once_with()

    def test_window_size_without_monitor(self):
        display = mock.Mock()
        display.get_monitors().get_n_items.return_value = 0
        with mock.patch.object(self.app.config.data, "getint",
                               side_effect=lambda *_args, fallback: fallback):
            self.assertEqual(self.app.config.window_size(display), (700, 600))

    def test_color_scheme(self):
        manager = Adw.StyleManager.get_default()
        self.addCleanup(manager.set_color_scheme, manager.get_color_scheme())
        for theme, scheme in [("dark", Adw.ColorScheme.FORCE_DARK),
                              ("light", Adw.ColorScheme.FORCE_LIGHT),
                              ("", Adw.ColorScheme.PREFER_LIGHT)]:
            with self.subTest(theme=theme), \
                    mock.patch.object(self.app.config, "theme", return_value=theme):
                self.app.set_color_scheme()
                self.assertEqual(manager.get_color_scheme(), scheme)

    def test_focus_in_hidden_menu(self):
        """The focus must not stay on an item of a hidden menu"""
        menu = self.app.uiXML.get_object("main_menu_button").get_popover()
        self.assertFalse(menu.get_mapped())
        window = mock.Mock()
        window.get_focus.return_value = menu.get_first_child()
        with mock.patch.object(self.app, "restore_focus", return_value=False) as restore_focus:
            self.app.focus_widget_changed(window, None)
            process_events(lambda: restore_focus.called)
        restore_focus.assert_called_once_with(False)

    def test_error_message_dialog(self):
        with answer_dialog(lambda d: d.response(Gtk.ResponseType.OK)) as shown:
            self.app.error_message_dialog("Some error")
        self.assertEqual(shown[0].get_property("text"), "Some error")

    def test_close_dialog(self):
        """Closing the window of a dialog is the same as cancelling it"""
        dialog = core.PasswordDialog(self.app.window, "file.pdf")
        with answer_dialog(lambda d: d.close()):
            with self.assertRaises(core._UnknownPasswordException):
                dialog.get_password()
        dialog = Gtk.Dialog(transient_for=self.app.window)
        with answer_dialog(lambda d: d.close()):
            self.assertEqual(core.dialog_run(dialog), Gtk.ResponseType.DELETE_EVENT)
        dialog.destroy()

    def test_print_error(self):
        self._load("test.pdf")
        real_run = Gtk.PrintOperation.run

        def run(operation, _action, parent):
            """Print without the print dialog, to a file which can not be written"""
            operation.set_export_filename(os.path.join(TMP, "missing", "out.pdf"))
            return real_run(operation, Gtk.PrintOperationAction.EXPORT, parent)

        with mock.patch.object(Gtk.PrintOperation, "run", run), \
                answer_dialog(lambda d: d.response(Gtk.ResponseType.CLOSE)) as shown:
            exporter.PrintOperation(self.app).run()
        self.assertTrue(shown[0].get_property("text"))
        # The window is usable again
        self.assertTrue(self.app.sw.is_sensitive())

    def test_page_handling_dialog(self):
        """The dialog shown before the native print dialog on Windows"""
        def fill(dialog, response):
            widget = dialog.get_content_area().get_first_child().get_first_child()
            widget.combo.set_active_id("PRINTABLE")
            widget.cb.set_active(False)
            dialog.response(response)

        for response, printed in [(Gtk.ResponseType.OK, True), (Gtk.ResponseType.CANCEL, False)]:
            with self.subTest(printed=printed), \
                    mock.patch.object(Gtk.PrintOperation, "run") as run, \
                    mock.patch.object(self.app.config, "scale_mode", return_value="FULL"), \
                    mock.patch.object(self.app.config, "auto_rotate", return_value=True):
                operation = exporter.PrintOperation(self.app)
                with windows(exporter), answer_dialog(lambda d: fill(d, response)):
                    operation.run()
                self.assertEqual(run.called, printed)
                self.assertEqual(operation.scale_mode, "PRINTABLE" if printed else "FULL")
                self.assertEqual(operation.auto_rotate, not printed)

    def test_new_instance_with_desktop_entry(self):
        """A new instance is started with the desktop entry if it runs this program"""
        path = os.path.join(TMP, "test.desktop")
        with open(path, "w") as f:
            f.write("[Desktop Entry]\nType=Application\nName=Test\nExec={} %F\n".format(
                sys.executable))
        info = Gio.DesktopAppInfo.new_from_filename(path)
        self.assertIsNotNone(info)
        with mock.patch.object(pa.Gio.DesktopAppInfo, "new", return_value=info):
            with mock.patch.object(sys, "argv", ["/an/other/program"]):
                self.assertIsNone(self.app.desktop_app_info())
            with mock.patch.object(sys, "argv", [sys.executable]):
                self.assertIs(self.app.desktop_app_info(), info)
        app_info = mock.Mock()
        with mock.patch.object(self.app, "desktop_app_info", return_value=app_info), \
                mock.patch("subprocess.Popen") as popen:
            self.app.on_action_new(filenames=["/tmp/a.pdf", "/tmp/b.pdf"])
        popen.assert_not_called()
        files, _context = app_info.launch.call_args[0]
        self.assertEqual([f.get_path() for f in files], ["/tmp/a.pdf", "/tmp/b.pdf"])

    def test_drag_icon(self):
        self._load("test.pdf")
        path = self.app.model[0].path
        single = self.app.create_drag_icon(path, 1)
        multiple = self.app.create_drag_icon(path, 2)
        # The second sheet makes the icon larger
        self.assertEqual(multiple.get_width(), single.get_width() + 5)
        self.assertEqual(multiple.get_height(), single.get_height() + 5)
        self.assertIsNone(self.app.create_drag_icon(None, 1))
        with mock.patch("sys.byteorder", "big"), \
                mock.patch.object(Gdk.MemoryTexture, "new") as new:
            self.app.create_drag_icon(path, 1)
        self.assertEqual(new.call_args[0][2], Gdk.MemoryFormat.A8R8G8B8_PREMULTIPLIED)

    def test_drag_cancel_nt(self):
        """Pages must not be deleted when a drag is cancelled"""
        self.assertTrue(self.app.iv_drag_cancel_nt(None, None, None))
        with mock.patch.object(self.app, "iv_dnd_data_delete") as delete:
            self.app.iv_drag_end(None, None, True)
            delete.assert_not_called()
            # Only that drag was cancelled
            self.app.iv_drag_end(None, None, True)
            delete.assert_called_once_with()

    def test_drop_read_error(self):
        """The drop is finished without any action if the data can not be read"""
        error = GLib.Error("Can not read")
        drop = mock.Mock()
        drop.read_finish.side_effect = error
        self.app.iv_dnd_read_ready(drop, None)
        drop.finish.assert_called_once_with(0)
        drop = mock.Mock()
        output = mock.Mock()
        output.splice_finish.side_effect = error
        self.app.iv_dnd_splice_ready(output, None, drop)
        drop.finish.assert_called_once_with(0)
        drop = mock.Mock()
        drop.read_value_finish.side_effect = error
        self.app.sw_dnd_read_ready(drop, None)
        drop.finish.assert_called_once_with(0)

    def test_drop_nothing_to_do(self):
        self._load("test.pdf")
        self.app.drag_path = self.app.model[0].path
        self.app.drag_pos = Gtk.IconViewDropPosition.DROP_LEFT
        move = Gdk.DragAction.MOVE
        with mock.patch.object(self.app.undomanager, "commit") as commit:
            self.assertEqual(self.app.iv_dnd_received_data("MODEL_ROW_INTERN", [], move), 0)
            # Move the first page before itself
            self.assertEqual(self.app.iv_dnd_received_data("MODEL_ROW_INTERN", ["0"], move), move)
            commit.assert_not_called()
        self.assertEqual(self._page_numbers(), [1, 2])
        # The source must not delete its pages if they could not be added
        with mock.patch.object(self.app, "deserialize", return_value=[]):
            self.assertEqual(self.app.iv_dnd_received_data("MODEL_ROW_EXTERN", ["x"], move),
                             Gdk.DragAction.COPY)

    def _drop_mock(self, actions, display="GdkX11Display"):
        drop = mock.Mock()
        drop.get_actions.return_value = actions
        drop.get_display.return_value = types.SimpleNamespace(
            __gtype__=types.SimpleNamespace(name=display))
        return drop

    def test_drag_motion_action(self):
        self.app.model.clear()
        self.addCleanup(self.app.iv_dnd_leave_end)
        copy, move = Gdk.DragAction.COPY, Gdk.DragAction.MOVE
        for actions, display, expected in [(move, "GdkX11Display", move),
                                           (copy, "GdkX11Display", copy),
                                           (copy, "GdkWaylandDisplay", move)]:
            with self.subTest(actions=actions, display=display):
                drop = self._drop_mock(actions, display)
                self.assertEqual(self.app.iv_dnd_motion(None, drop, 100, 100), expected)

    def test_drag_motion_modal_dialog(self):
        """Nothing can be dropped while a dialog is open"""
        dialog = Gtk.Dialog(transient_for=self.app.window)
        dialog.present()
        self.addCleanup(dialog.destroy)
        drop = self._drop_mock(Gdk.DragAction.MOVE)
        self.assertEqual(self.app.iv_dnd_motion(None, drop, 100, 100), 0)

    def test_drag_motion_position(self):
        self._load("test.pdf")
        self.addCleanup(self.app.iv_dnd_leave_end)
        iconview = self.app.iconview
        first, last = self.app.model[0].path, self.app.model[1].path
        drop = self._drop_mock(Gdk.DragAction.MOVE)
        x, y = 200, 200

        def motion(path, found):
            """Move over a location where path is only found if found(dx, dy) is true. dx and dy
            are the distance to that location."""
            with mock.patch.object(
                    iconview, "get_path_at_pos",
                    lambda px, py: path if found(px - x, py - y - scrolled) else None):
                return self.app.iv_dnd_motion(None, drop, x, y)

        for scrolled in (0, 30):
            with self.subTest(scrolled=scrolled), \
                    mock.patch.object(pa, "widget_to_bin_coords",
                                      lambda _iconview, px, py: (px, py + scrolled)):
                # Right of a page
                self.assertEqual(motion(first, lambda dx, dy: dx < 0 and dy == 0),
                                 Gdk.DragAction.MOVE)
                self.assertEqual(iconview.get_drag_dest_item(),
                                 (first, Gtk.IconViewDropPosition.DROP_RIGHT))
                # Between two rows the previous location is kept
                self.assertEqual(motion(last, lambda dx, dy: dx < 0 and dy < 0),
                                 Gdk.DragAction.MOVE)
                self.assertEqual(iconview.get_drag_dest_item()[0], first)
                # Far from any page
                self.assertEqual(motion(first, lambda dx, dy: dx > 0 and dy > 0), 0)

    def test_scroll_while_drag_select(self):
        """Scrolling with the mouse wheel extends the selection while the button is pressed"""
        for state, changed, updates in [(Gdk.ModifierType.BUTTON1_MASK, True, 1),
                                        (Gdk.ModifierType.BUTTON1_MASK, False, 0),
                                        (Gdk.ModifierType(0), True, 0)]:
            with self.subTest(state=state, changed=changed), \
                    mock.patch.object(pa, "ControllerEvent") as event, \
                    mock.patch.object(self.app, "sw") as sw, \
                    mock.patch.object(self.app, "iv_drag_select") as drag_select, \
                    mock.patch.object(self.app, "iv_selection_changed") as selection_changed:
                event.return_value.state = state
                # Independent of the size of the window and of the pages
                vadj = Gtk.Adjustment(value=100, upper=1000, page_size=200, step_increment=75)
                sw.get_vadjustment.return_value = vadj
                drag_select.motion.return_value = changed
                self.assertEqual(self.app.sw_scroll_event(None, 0, 2), Gdk.EVENT_STOP)
                self.assertEqual(vadj.get_value(), 250)
                if state:
                    drag_select.motion.assert_called_once_with(step=150)
                else:
                    drag_select.motion.assert_not_called()
                self.assertEqual(selection_changed.call_count, updates)

    def test_button_cancel_stops_autoscroll(self):
        self.app.iv_auto_scroll_timer = GLib.timeout_add(10000, lambda: True)
        source = GLib.MainContext.default().find_source_by_id(self.app.iv_auto_scroll_timer)
        self.app.iv_button_cancel(None, None)
        self.assertIsNone(self.app.iv_auto_scroll_timer)
        self.assertTrue(source.is_destroyed())

    def test_scroll_after_layout(self):
        """The view is scrolled only once even if several layouts were done meanwhile"""
        self._load("test.pdf")
        iconview = self.app.iconview
        with mock.patch.object(iconview, "scroll_to_path") as scroll_to_path:
            iconview.scroll_to_path_after_layout(self.app.model[1].path)
            self.assertFalse(iconview._scroll_pending())
            self.assertFalse(iconview._scroll_pending())
        scroll_to_path.assert_called_once_with(self.app.model[1].path, False, 0, 0)

    def test_cell_size(self):
        self._load("test.pdf")
        # Not the cell of the application, it has a fixed size
        cell = CellRendererImage()
        cell.set_page(self.app.model[0][0])
        width, height = cell.get_size()
        minimum, natural = cell.get_preferred_width(self.app.iconview)
        self.assertEqual((minimum, natural), (width, width))
        minimum, natural = cell.get_preferred_height(self.app.iconview)
        self.assertEqual((minimum, natural), (height, height))


class Win32TitlebarTest(AppTest):
    """Run the application with os.name == "nt" and a mocked Win32 API"""

    HWND = 1234

    @classmethod
    def _activate(cls):
        cls.windll = mock.Mock()
        cls.css_provider = mock.Mock(spec=["load_from_data"])
        # Window procedures are only stored by the mock. Windows would call them.
        cls.wndprocs = []
        cls.windll.user32.SetWindowLongPtrW.side_effect = \
            lambda _hwnd, _index, proc: cls.wndprocs.append(proc)
        cls.windll.user32.CallWindowProcW.return_value = 42
        cls.windll.dwmapi.DwmSetWindowAttribute.return_value = 0
        cls.app.config.set_maximized(True)
        patches = [
            mock.patch("ctypes.windll", cls.windll, create=True),
            mock.patch("ctypes.WINFUNCTYPE", ctypes.CFUNCTYPE, create=True),
            mock.patch.object(pa, "_win32_surface_handle", return_value=cls.HWND),
            mock.patch.object(pa, "OpenKey", create=True),
            mock.patch.object(pa, "HKEY_CURRENT_USER", create=True),
            # AppsUseLightTheme = 0
            mock.patch.object(pa, "QueryValueEx", return_value=(0, 4), create=True),
            # GTK < 4.12 has no Gtk.CssProvider.load_from_string()
            mock.patch.object(Gtk, "CssProvider", return_value=cls.css_provider),
            mock.patch.object(Gtk.StyleContext, "add_provider_for_display"),
        ]
        for p in patches:
            p.start()
            cls.addClassCleanup(p.stop)
        with windows(pa):
            super()._activate()

    def _update_theme(self):
        self.windll.dwmapi.DwmSetWindowAttribute.reset_mock()
        self.app._PdfArranger__update_native_titlebar_theme()
        return [c[0][1] for c in self.windll.dwmapi.DwmSetWindowAttribute.call_args_list]

    def _window_pos_changing(self, wndproc, message=0x0046):
        """Send a message with a WINDOWPOS structure, return its flags"""
        class WINDOWPOS(ctypes.Structure):
            _fields_ = [("hwnd", ctypes.c_void_p), ("hwndInsertAfter", ctypes.c_void_p),
                        ("x", ctypes.c_int), ("y", ctypes.c_int), ("cx", ctypes.c_int),
                        ("cy", ctypes.c_int), ("flags", ctypes.c_uint)]

        pos = WINDOWPOS(flags=0x0010)
        self.assertEqual(wndproc(self.HWND, message, 0, ctypes.addressof(pos)), 42)
        return pos.flags

    def test_css_with_old_gtk(self):
        self.css_provider.load_from_data.assert_called_once()
        self.assertIsInstance(self.css_provider.load_from_data.call_args[0][0], bytes)

    def test_toolbar(self):
        """The header bar is replaced by a plain toolbar at the top of the window"""
        self.assertIsNone(self.app.window.get_titlebar())
        toolbar = self.app.uiXML.get_object("main_box").get_first_child()
        self.assertIs(toolbar, self.app.header_bar)
        self.assertIsInstance(toolbar, Gtk.CenterBox)
        self.assertTrue(self.app.uiXML.get_object("main_menu_button").is_ancestor(toolbar))

    def test_maximized_with_win32_api(self):
        self.windll.user32.ShowWindow.assert_called_once()
        hwnd, command = self.windll.user32.ShowWindow.call_args[0]
        self.assertEqual((hwnd.value, command), (self.HWND, 3))

    def test_dark_theme_from_registry(self):
        self.assertEqual(Adw.StyleManager.get_default().get_color_scheme(),
                         Adw.ColorScheme.PREFER_DARK)

    def test_titlebar_theme(self):
        self.assertEqual(self._update_theme(), [20])
        # Before Windows 10 20H1
        with mock.patch.object(self.windll.dwmapi.DwmSetWindowAttribute, "return_value", 1):
            self.assertEqual(self._update_theme(), [20, 19])
        with mock.patch.object(pa, "_win32_surface_handle", side_effect=OSError):
            self.assertEqual(self._update_theme(), [])
        with mock.patch.object(pa, "Adw", None):
            self.assertEqual(self._update_theme(), [])

    def test_false_unmaximize(self):
        wndproc = self.app.window._win32_wndproc
        with mock.patch.object(self.app.window, "is_maximized", return_value=True):
            self.assertEqual(self._window_pos_changing(wndproc), 0x0013)
            # Other messages are not changed
            self.assertEqual(self._window_pos_changing(wndproc, 0x0047), 0x0010)
        with mock.patch.object(self.app.window, "is_maximized", return_value=False):
            self.assertEqual(self._window_pos_changing(wndproc), 0x0010)

    def test_false_menu_move(self):
        menu_button = self.app.uiXML.get_object("main_menu_button")
        menu_button.popup()
        popover = menu_button.get_popover()
        process_events(popover.get_mapped)
        self.assertEqual(self._window_pos_changing(popover._win32_wndproc), 0x0012)
        menu_button.popdown()
        process_events(lambda: not popover.get_mapped())
        self.assertEqual(self._window_pos_changing(popover._win32_wndproc), 0x0010)

    def test_no_surface_handle(self):
        """The window procedure is not replaced if the native handle is not available"""
        self.windll.user32.SetWindowLongPtrW.reset_mock()
        with mock.patch.object(pa, "_win32_surface_handle", side_effect=OSError):
            self.app._PdfArranger__hook_win32_wndproc(self.app.window, 0, None)
        self.windll.user32.SetWindowLongPtrW.assert_not_called()


class SurfaceHandleTest(unittest.TestCase):
    def test_surface_handle(self):
        window = Gtk.Window()
        window.realize()
        self.addCleanup(window.destroy)
        surface = window.get_surface()
        with mock.patch("ctypes.CDLL") as cdll:
            get_handle = cdll.return_value.gdk_win32_surface_get_handle
            get_handle.return_value = 1234
            self.assertEqual(pa._win32_surface_handle(surface), 1234)
        # The function gets the address of the GdkSurface
        get_handle.assert_called_once_with(hash(surface))


class WaitAsyncTest(unittest.TestCase):
    def test_error(self):
        finish = mock.Mock(side_effect=GLib.Error("failed"))
        self.assertIsNone(core.wait_async(
            lambda _cancellable, callback: GLib.idle_add(callback, None, None), finish))
        finish.assert_called_once()

    def test_timeout(self):
        """An operation which never finishes is cancelled"""
        cancellables = []
        self.assertIsNone(core.wait_async(
            lambda cancellable, _callback: cancellables.append(cancellable), None, timeout=1))
        self.assertTrue(cancellables[0].is_cancelled())


class DrawingAreaTest(unittest.TestCase):
    def test_zoom_without_size(self):
        """Zooming is ignored as long as the drawing area or the page has no size"""
        widget = mock.Mock(da_size_pending=(1, 1))
        pageutils.DrawingAreaWidget.zoom_at_pointer(widget, 2, 0, 0)
        widget.page_rect.assert_not_called()
        widget = mock.Mock(da_size_pending=(100, 100))
        widget.page_rect.return_value = 50, 50, 0, 0
        pageutils.DrawingAreaWidget.zoom_at_pointer(widget, 2, 0, 0)
        widget.da.set_size_request.assert_not_called()


class StartTest(unittest.TestCase):
    """Test the checks done when the main module is loaded"""

    def test_darwin_schema(self):
        with mock.patch("platform.system", return_value="Darwin"), \
                mock.patch("subprocess.run") as run:
            run.return_value.stdout = "org.gtk.gtk4.Settings.ColorChooser selected-color"
            self.assertTrue(pa.check_gtk_schema_exists())
            run.return_value.stdout = ""
            self.assertFalse(pa.check_gtk_schema_exists())

    def test_gtk_too_old(self):
        """Load the module on Windows with an old GTK and without libadwaita"""
        def require_version(namespace, _version):
            if namespace == "Adw":
                raise ValueError("Namespace Adw not available")

        with mock.patch.dict(os.environ), \
                mock.patch.dict(sys.modules, winreg=mock.Mock()), \
                mock.patch("os.name", "nt"), \
                mock.patch("gi.require_version", require_version), \
                mock.patch.object(Gtk, "check_version", return_value="GTK version too old"):
            os.environ.pop("GTK_CSD", None)
            with self.assertRaisesRegex(Exception, "Required GTK version is 4.6"):
                runpy.run_path(pa.__file__)
            self.assertEqual(os.environ["GTK_CSD"], "0")


if __name__ == "__main__":
    unittest.main()
