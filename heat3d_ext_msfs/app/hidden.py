"""
A desktop of its own for windows nobody should see: tests, `--gui-selftest`, pictures.

Windows gives a thread the desktop its windows open on. `use()` makes one that is never switched to and puts this
thread on it: what opens there cannot appear on the user's screen, not even for a moment, and cannot take the focus.
`HEAT3D_HIDDEN=1` in the environment does the same to a program from its first line (entry.py), so what a test starts
is hidden too. Elsewhere there is nothing to do: tests there run without a display, or on one of their own (xvfb).
"""

from __future__ import annotations

import os
import sys

ENV = "HEAT3D_HIDDEN"
_desk = None  # the desktop lives as long as its handle


def _user32():
    import ctypes
    from ctypes import wintypes as w

    u = ctypes.WinDLL("user32", use_last_error=True)
    u.CreateDesktopW.restype = w.HANDLE
    u.CreateDesktopW.argtypes = [w.LPCWSTR, w.LPCWSTR, w.LPVOID, w.DWORD, w.DWORD, w.LPVOID]
    u.SetThreadDesktop.argtypes = [w.HANDLE]
    u.GetThreadDesktop.restype = w.HANDLE
    u.GetThreadDesktop.argtypes = [w.DWORD]
    u.GetUserObjectInformationW.argtypes = [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD, w.LPVOID]
    return u


def desktop() -> str:
    """The name of the desktop this thread's windows open on ("Default" is the user's); "" off Windows."""
    if sys.platform != "win32":
        return ""
    import ctypes

    buf = ctypes.create_unicode_buffer(256)
    u = _user32()
    u.GetUserObjectInformationW(u.GetThreadDesktop(ctypes.windll.kernel32.GetCurrentThreadId()), 2, buf, ctypes.sizeof(buf), None)
    return buf.value


def visible() -> bool:
    """Windows of this thread would open on the user's screen."""
    return desktop().lower() == "default"


def use() -> bool:
    """Put this thread, and the programs it starts, on a hidden desktop. Before the thread's first window."""
    global _desk
    os.environ[ENV] = "1"
    if sys.platform != "win32" or not visible():
        return True
    import ctypes

    u = _user32()
    if _desk is None:
        _desk = u.CreateDesktopW(f"heat3d-hidden-{os.getpid()}", None, None, 0, 0x10000000, None)  # GENERIC_ALL
        if not _desk:
            raise OSError(ctypes.get_last_error(), "no hidden desktop")
    if not u.SetThreadDesktop(_desk):
        raise OSError(ctypes.get_last_error(), "this thread has a window already")
    return True


def guard() -> None:
    """For tests: `use()`, and from now on a window on the user's desktop is an error instead of a window."""
    use()
    try:
        import tkinter
    except ImportError:
        return
    if getattr(tkinter.Tk, "_heat3d_guard", False):
        return
    orig = tkinter.Tk.__init__

    def init(self, *a, **kw):
        if visible():
            raise AssertionError("a test opens a window on the user's desktop (app/hidden.py `use`)")
        orig(self, *a, **kw)

    tkinter.Tk.__init__ = init
    tkinter.Tk._heat3d_guard = True
