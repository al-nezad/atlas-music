"""Small Win32 helpers via ctypes (no pywin32 dependency)."""
from __future__ import annotations

import ctypes
import logging
import sys
from ctypes import wintypes

log = logging.getLogger('atlasmusic.win')

IS_WINDOWS = sys.platform == 'win32'

ERROR_ALREADY_EXISTS = 183
SW_RESTORE = 9
MB_OK = 0x0
MB_ICONERROR = 0x10
MB_ICONWARNING = 0x30
MB_SETFOREGROUND = 0x10000
MB_TOPMOST = 0x40000
GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x8
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
SWP_NOSIZE = 0x1
SWP_NOMOVE = 0x2
SWP_NOZORDER = 0x4
SWP_NOACTIVATE = 0x10
MONITOR_DEFAULTTONEAREST = 2

if IS_WINDOWS:
    user32 = ctypes.WinDLL('user32', use_last_error=True)
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)

    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowW.restype = wintypes.HWND
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
    user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    user32.MonitorFromWindow.restype = wintypes.HMONITOR
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                    ctypes.c_int, ctypes.c_int, wintypes.UINT]
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = ctypes.c_long
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    user32.OpenInputDesktop.restype = wintypes.HANDLE
    user32.CloseDesktop.argtypes = [wintypes.HANDLE]
    try:
        user32.GetDpiForWindow.argtypes = [wintypes.HWND]
        user32.GetDpiForWindow.restype = wintypes.UINT
    except AttributeError:  # pre Win10 1607
        pass


class MONITORINFO(ctypes.Structure):
    _fields_ = [('cbSize', wintypes.DWORD), ('rcMonitor', wintypes.RECT),
                ('rcWork', wintypes.RECT), ('dwFlags', wintypes.DWORD)]


if IS_WINDOWS:
    user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]


class SingleInstance:
    """Named mutex. `acquired` is False when another instance already holds it."""

    def __init__(self, name: str):
        self.name = name
        self.handle = None
        self.acquired = True
        if not IS_WINDOWS:
            return
        self.handle = kernel32.CreateMutexW(None, False, name)
        last = ctypes.get_last_error()
        if not self.handle:
            log.warning('CreateMutexW failed (%s); continuing without single-instance guard', last)
            return
        if last == ERROR_ALREADY_EXISTS:
            self.acquired = False

    def release(self) -> None:
        if self.handle:
            kernel32.CloseHandle(self.handle)
            self.handle = None


def bring_to_front(title: str) -> bool:
    if not IS_WINDOWS:
        return False
    # Only a WinForms top-level window titled exactly `title` counts (SEC-09: never focus a foreign
    # window that merely shares the title, e.g. a browser tab's window has a longer title anyway).
    hwnd = user32.FindWindowW(None, title)
    if not hwnd:
        return False
    cls = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, cls, 256)
    if not cls.value.startswith('WindowsForms10.'):
        return False
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    user32.SetForegroundWindow(hwnd)
    return True


def message_box(text: str, title: str = 'Atlas Music', warning: bool = False) -> None:
    if not IS_WINDOWS:
        print(f'{title}: {text}', file=sys.stderr)
        return
    flags = MB_OK | (MB_ICONWARNING if warning else MB_ICONERROR) | MB_SETFOREGROUND | MB_TOPMOST
    user32.MessageBoxW(None, text, title, flags)


def dpi_scale(hwnd: int) -> float:
    try:
        dpi = user32.GetDpiForWindow(hwnd)
        return (dpi or 96) / 96.0
    except Exception:
        return 1.0


def window_rect(hwnd: int) -> tuple[int, int, int, int]:
    r = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(r)):
        raise OSError('GetWindowRect failed')
    return r.left, r.top, r.right - r.left, r.bottom - r.top


def work_area(hwnd: int) -> tuple[int, int, int, int]:
    """(x, y, w, h) of the work area (excludes taskbar) of the monitor nearest the window, physical px."""
    mon = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
    mi = MONITORINFO()
    mi.cbSize = ctypes.sizeof(MONITORINFO)
    if not mon or not user32.GetMonitorInfoW(mon, ctypes.byref(mi)):
        raise OSError('GetMonitorInfoW failed')
    r = mi.rcWork
    return r.left, r.top, r.right - r.left, r.bottom - r.top


def monitor_rect(hwnd: int) -> tuple[int, int, int, int]:
    """(x, y, w, h) of the full monitor nearest the window, physical px."""
    mon = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
    mi = MONITORINFO()
    mi.cbSize = ctypes.sizeof(MONITORINFO)
    if not mon or not user32.GetMonitorInfoW(mon, ctypes.byref(mi)):
        raise OSError('GetMonitorInfoW failed')
    r = mi.rcMonitor
    return r.left, r.top, r.right - r.left, r.bottom - r.top


def set_window_pos(hwnd: int, x: int, y: int, w: int, h: int) -> bool:
    return bool(user32.SetWindowPos(hwnd, None, int(x), int(y), int(w), int(h),
                                    SWP_NOZORDER | SWP_NOACTIVATE))


def set_topmost(hwnd: int, on_top: bool) -> bool:
    after = HWND_TOPMOST if on_top else HWND_NOTOPMOST
    return bool(user32.SetWindowPos(hwnd, after, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE))


def is_topmost(hwnd: int) -> bool:
    return bool(user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST)


DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWCP_ROUND = 2


def round_corners(hwnd: int) -> bool:
    """Windows 11 rounded corners for a frameless window. No-op (False) on Windows 10."""
    if not IS_WINDOWS or not hwnd:
        return False
    try:
        dwm = ctypes.WinDLL('dwmapi')
        dwm.DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        dwm.DwmSetWindowAttribute.restype = ctypes.c_long
        pref = ctypes.c_int(DWMWCP_ROUND)
        return dwm.DwmSetWindowAttribute(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE,
                                         ctypes.byref(pref), ctypes.sizeof(pref)) == 0
    except Exception:
        return False


GA_ROOT = 2
DESKTOP_SWITCHDESKTOP = 0x0100


def is_foreground(hwnd: int) -> bool:
    fg = user32.GetForegroundWindow()
    if not fg:
        return False
    root = user32.GetAncestor(fg, GA_ROOT) or fg
    return int(root) == int(hwnd)


def session_locked() -> bool:
    """True while the workstation is locked (or the secure desktop is shown): the input desktop
    cannot be opened from the user's session then. Display-off without lock is not detected."""
    h = user32.OpenInputDesktop(0, False, DESKTOP_SWITCHDESKTOP)
    if not h:
        return True
    user32.CloseDesktop(h)
    return False


SM_SHUTTINGDOWN = 0x2000


def shutting_down() -> bool:
    """True while Windows is logging off / shutting down (never cancel a close then)."""
    try:
        return bool(user32.GetSystemMetrics(SM_SHUTTINGDOWN))
    except Exception:
        return False


def is_window(hwnd: int) -> bool:
    return bool(hwnd) and bool(user32.IsWindow(hwnd))


# ---- WebView2 runtime detection (mirrors pywebview's winforms._is_chromium registry probe) -------
_WEBVIEW2_CLIENT_KEYS = (
    '{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}',  # Evergreen runtime
    '{2CD8A007-E189-409D-A2C8-9AF4EF3C72AA}',  # Beta
    '{0D50BFEC-CD6A-4F9A-964C-C7416E3ACB10}',  # Dev
    '{65C35B14-6C1D-4122-AC46-7148CC9D6497}',  # Canary
)


def webview2_version() -> str | None:
    """Installed WebView2 runtime version, or None if not found."""
    if not IS_WINDOWS:
        return None
    import winreg
    best = None
    for key in _WEBVIEW2_CLIENT_KEYS:
        for hive, sub in ((winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients'),
                          (winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\Microsoft\EdgeUpdate\Clients'),
                          (winreg.HKEY_CURRENT_USER, r'SOFTWARE\Microsoft\EdgeUpdate\Clients')):
            try:
                with winreg.OpenKey(hive, sub + '\\' + key) as k:
                    pv, _ = winreg.QueryValueEx(k, 'pv')
                    if pv and str(pv) != '0.0.0.0':
                        best = best or str(pv)
            except OSError:
                continue
    return best


def version_at_least(version: str, minimum: str) -> bool:
    try:
        a = [int(x) for x in version.split('.')]
        b = [int(x) for x in minimum.split('.')]
    except ValueError:
        return False
    return a >= b
