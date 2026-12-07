"""Receive local file drops from the Windows shell on a Tk reader window."""
import ctypes as ct
from ctypes import wintypes as wt
import sys


def _api(library, name, result, *args):
    function = getattr(library, name)
    function.restype = result
    function.argtypes = args
    return function


if sys.platform == "win32":
    user = ct.WinDLL("user32", use_last_error=True)
    shell = ct.WinDLL("shell32")
    controls = ct.WinDLL("comctl32", use_last_error=True)
    _proc = ct.WINFUNCTYPE(ct.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM,
                           ct.c_size_t, ct.c_size_t)
    _install = _api(controls, "SetWindowSubclass", wt.BOOL, wt.HWND, _proc, ct.c_size_t, ct.c_size_t)
    _remove = _api(controls, "RemoveWindowSubclass", wt.BOOL, wt.HWND, _proc, ct.c_size_t)
    _forward = _api(controls, "DefSubclassProc", ct.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
    _accept = _api(shell, "DragAcceptFiles", None, wt.HWND, wt.BOOL)
    _query = _api(shell, "DragQueryFileW", wt.UINT, wt.HANDLE, wt.UINT, wt.LPWSTR, wt.UINT)
    _position = _api(shell, "DragQueryPoint", wt.BOOL, wt.HANDLE, ct.POINTER(wt.POINT))
    _finish = _api(shell, "DragFinish", None, wt.HANDLE)
    _ancestor = _api(user, "GetAncestor", wt.HWND, wt.HWND, wt.UINT)
    _to_screen = _api(user, "ClientToScreen", wt.BOOL, wt.HWND, ct.POINTER(wt.POINT))


class FileDrop:
    """Call callback(tuple_of_paths, screen_x, screen_y) on Tk's GUI thread."""
    def __init__(self, root, callback):
        self.root, self.callback = root, callback
        self.windows = set()
        self.bindings = {}
        self.pending = []
        self.poll_job = None
        if sys.platform == "win32":
            self.proc = _proc(self._receive)
            try:
                self._attach()
                self.bindings["<Map>"] = root.bind("<Map>", self._mapped, add="+")
                self.bindings["<Destroy>"] = root.bind("<Destroy>", self._destroyed, add="+")
            except Exception:
                self.close()
                raise

    def _attach(self):
        # Tk creates its decorated wrapper when the client is first mapped. A
        # shell drop over a child control can be routed to either ancestor.
        client = self.root.winfo_id()
        windows = {client, _ancestor(client, 2) or client}  # GA_ROOT
        for hwnd in self.windows - windows:
            self._detach(hwnd)
        for hwnd in windows - self.windows:
            if not _install(hwnd, self.proc, id(self), 0):
                raise ct.WinError(ct.get_last_error())
            self.windows.add(hwnd)
            _accept(hwnd, True)

    def _mapped(self, event):
        if event.widget is self.root:
            self._attach()

    def _destroyed(self, event):
        if event.widget is self.root:
            self.close()

    def _detach(self, hwnd):
        _accept(hwnd, False)
        _remove(hwnd, self.proc, id(self))
        self.windows.discard(hwnd)

    def _receive(self, hwnd, message, wparam, lparam, subclass, data):
        if message == 0x0082:  # WM_NCDESTROY, including a recreated Tk wrapper
            _remove(hwnd, self.proc, subclass)
            self.windows.discard(hwnd)
        if message != 0x0233:  # WM_DROPFILES
            return _forward(hwnd, message, wparam, lparam)
        try:
            point = wt.POINT()
            if _position(wparam, ct.byref(point)) and _to_screen(hwnd, ct.byref(point)):
                paths = []
                for index in range(_query(wparam, 0xFFFFFFFF, None, 0)):
                    size = _query(wparam, index, None, 0) + 1
                    buffer = ct.create_unicode_buffer(size)
                    if _query(wparam, index, buffer, size):
                        paths.append(buffer.value)
                if paths:
                    self.pending.append((tuple(paths), point.x, point.y))
        except Exception as error:
            # Tk can be dispatching an Explorer-posted message inside Tcl's
            # event pump. Even after_idle() here would re-enter _tkinter.
            self.pending.append(error)
        finally:
            _finish(wparam)
        return 0

    def drain(self):
        """Dispatch pending shell drops from the reader's existing Tk timer."""
        if not self.pending:
            return
        drops, self.pending = self.pending, []
        for drop in drops:
            if self.callback is None:
                break
            if isinstance(drop, Exception):
                self.root.report_callback_exception(type(drop), drop, drop.__traceback__)
            else:
                try:
                    self.callback(*drop)
                except Exception:
                    self.root.report_callback_exception(*sys.exc_info())

    def close(self):
        self.callback = None
        self.pending.clear()
        if self.poll_job is not None:
            self.root.after_cancel(self.poll_job)
            self.poll_job = None
        for hwnd in tuple(self.windows):
            self._detach(hwnd)
        for sequence, func in self.bindings.items():
            self.root.unbind(sequence, func)
        self.bindings.clear()


def bind_file_drop(widget, on_drop):
    """Existing callers take a list of files and the widget-relative x-coordinate."""
    drop = FileDrop(widget, lambda paths, x, y: on_drop(list(paths), x - widget.winfo_rootx()))
    def poll():
        drop.poll_job = None
        drop.drain()
        if drop.callback is not None:
            drop.poll_job = widget.after(100, poll)
    if sys.platform == "win32":
        drop.poll_job = widget.after(100, poll)
    return drop
