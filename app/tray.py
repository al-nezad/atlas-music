"""Notification-area (tray) icon + menu (PROTOCOL A8), pure Win32 via ctypes on its own thread.

Modelled on desk_cat's TrayHost: a hidden top-level window owns the icon (numeric uID, no GUID, so a
moved exe keeps working), re-adds it when Explorer restarts ("TaskbarCreated") and retries while the
shell is not ready yet. The menu is the native Win32 popup menu (TrackPopupMenuEx with TPM_RETURNCMD).

Menu: Show Atlas Music · Auto-sync (check) · Power profile > Performance/Balanced/Battery (radio) ·
Start with Windows (check) · Check for updates / Update available - vX (opens the release page) · Exit.
Left click / keyboard select = Show.

    tray = Tray(icon_path, state_fn, on_command)
    tray.start()                  # False if no tray could be created (the app runs on without it)
    tray.notify(title, text)      # balloon / toast (respects quiet hours)
    tray.stop()

`state_fn()` -> dict(auto_sync: bool, power_profile: str, start_with_windows: bool,
                     update_latest: str|None) is read when the menu opens.
`on_command(name, value)` runs ON THE TRAY THREAD; it must return quickly (hand real work to a thread).
Names: show, auto_sync(bool), power_profile(str), start_with_windows(bool), check_updates, open_update,
exit, endsession.
"""
from __future__ import annotations

import ctypes
import logging
import threading
import time
from ctypes import wintypes
from typing import Callable

log = logging.getLogger('atlasmusic.tray')

WM_DESTROY, WM_CLOSE, WM_COMMAND, WM_NULL, WM_TIMER = 0x0002, 0x0010, 0x0111, 0x0000, 0x0113
WM_QUERYENDSESSION, WM_ENDSESSION, WM_CONTEXTMENU = 0x0011, 0x0016, 0x007B
WM_LBUTTONUP, WM_RBUTTONUP = 0x0202, 0x0205
WM_APP = 0x8000
WM_APP_TRAY, WM_APP_NOTIFY, WM_APP_QUIT = WM_APP + 1, WM_APP + 2, WM_APP + 3
NIN_SELECT, NIN_KEYSELECT = 0x0400, 0x0401
NIM_ADD, NIM_MODIFY, NIM_DELETE, NIM_SETVERSION = 0, 1, 2, 4
NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO, NIF_SHOWTIP = 0x1, 0x2, 0x4, 0x10, 0x80
NIIF_INFO, NIIF_RESPECT_QUIET_TIME = 0x1, 0x80
NOTIFYICON_VERSION_4 = 4
IMAGE_ICON, LR_LOADFROMFILE, LR_DEFAULTSIZE = 1, 0x10, 0x40
SM_CXSMICON, SM_CYSMICON = 49, 50
MF_STRING, MF_POPUP, MF_SEPARATOR, MF_CHECKED, MF_GRAYED = 0x0, 0x10, 0x800, 0x8, 0x1
MFT_RADIOCHECK = 0x200
TPM_RIGHTBUTTON, TPM_RETURNCMD, TPM_NONOTIFY, TPM_BOTTOMALIGN = 0x2, 0x100, 0x80, 0x20
RETRY_TIMER = 1

ID_SHOW, ID_AUTOSYNC, ID_STARTUP, ID_UPDATES, ID_EXIT = 1, 2, 3, 4, 9
ID_POWER = {10: 'performance', 11: 'balanced', 12: 'battery'}

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [('cbSize', wintypes.UINT), ('style', wintypes.UINT), ('lpfnWndProc', WNDPROC),
                ('cbClsExtra', ctypes.c_int), ('cbWndExtra', ctypes.c_int), ('hInstance', wintypes.HINSTANCE),
                ('hIcon', wintypes.HICON), ('hCursor', wintypes.HANDLE), ('hbrBackground', wintypes.HBRUSH),
                ('lpszMenuName', wintypes.LPCWSTR), ('lpszClassName', wintypes.LPCWSTR), ('hIconSm', wintypes.HICON)]


class GUID(ctypes.Structure):
    _fields_ = [('Data1', wintypes.DWORD), ('Data2', wintypes.WORD), ('Data3', wintypes.WORD),
                ('Data4', ctypes.c_ubyte * 8)]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [('cbSize', wintypes.DWORD), ('hWnd', wintypes.HWND), ('uID', wintypes.UINT),
                ('uFlags', wintypes.UINT), ('uCallbackMessage', wintypes.UINT), ('hIcon', wintypes.HICON),
                ('szTip', ctypes.c_wchar * 128), ('dwState', wintypes.DWORD), ('dwStateMask', wintypes.DWORD),
                ('szInfo', ctypes.c_wchar * 256), ('uVersion', wintypes.UINT), ('szInfoTitle', ctypes.c_wchar * 64),
                ('dwInfoFlags', wintypes.DWORD), ('guidItem', GUID), ('hBalloonIcon', wintypes.HICON)]


class MSG(ctypes.Structure):
    _fields_ = [('hwnd', wintypes.HWND), ('message', wintypes.UINT), ('wParam', wintypes.WPARAM),
                ('lParam', wintypes.LPARAM), ('time', wintypes.DWORD), ('pt', wintypes.POINT),
                ('lPrivate', wintypes.DWORD)]


_u = ctypes.WinDLL('user32', use_last_error=True)
_k = ctypes.WinDLL('kernel32', use_last_error=True)
_sh = ctypes.WinDLL('shell32', use_last_error=True)
_u.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_u.DefWindowProcW.restype = LRESULT
_u.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
_u.RegisterClassExW.restype = wintypes.ATOM
_u.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int,
                               ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.HMENU,
                               wintypes.HINSTANCE, ctypes.c_void_p]
_u.CreateWindowExW.restype = wintypes.HWND
_u.DestroyWindow.argtypes = [wintypes.HWND]
_u.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_u.GetMessageW.argtypes = [ctypes.POINTER(MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
_u.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
_u.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
_u.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int,
                          wintypes.UINT]
_u.LoadImageW.restype = wintypes.HANDLE
_u.DestroyIcon.argtypes = [wintypes.HICON]
_u.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
_u.RegisterWindowMessageW.restype = wintypes.UINT
_u.CreatePopupMenu.restype = wintypes.HMENU
_u.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
_u.TrackPopupMenuEx.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.HWND,
                                ctypes.c_void_p]
_u.TrackPopupMenuEx.restype = wintypes.BOOL
_u.DestroyMenu.argtypes = [wintypes.HMENU]
_u.SetForegroundWindow.argtypes = [wintypes.HWND]
_u.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
_u.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
_u.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
_u.CheckMenuRadioItem.argtypes = [wintypes.HMENU, wintypes.UINT, wintypes.UINT, wintypes.UINT, wintypes.UINT]
_k.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
_k.GetModuleHandleW.restype = wintypes.HMODULE
_sh.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
_sh.Shell_NotifyIconW.restype = wintypes.BOOL

CLASS_NAME = 'AtlasMusic.TrayHost'
TIP = 'Atlas Music'


def build_menu_items(state: dict) -> list[tuple]:
    """Pure description of the menu (unit-tested): (id|None, label, flags, children)."""
    power = state.get('power_profile', 'balanced')
    latest = state.get('update_latest')
    upd = (f'Update available - v{latest}' if latest else 'Check for updates')
    return [
        (ID_SHOW, 'Show Atlas Music', MF_STRING, None),
        (None, '', MF_SEPARATOR, None),
        (ID_AUTOSYNC, 'Auto-sync', MF_STRING | (MF_CHECKED if state.get('auto_sync') else 0), None),
        (None, 'Power profile', MF_POPUP, [
            (pid, name.capitalize(), MF_STRING | (MF_CHECKED if name == power else 0), None)
            for pid, name in ID_POWER.items()]),
        (ID_STARTUP, 'Start with Windows', MF_STRING | (MF_CHECKED if state.get('start_with_windows') else 0), None),
        (ID_UPDATES, upd, MF_STRING, None),
        (None, '', MF_SEPARATOR, None),
        (ID_EXIT, 'Exit', MF_STRING, None),
    ]


def command_for(item_id: int, state: dict) -> tuple[str, object] | None:
    """Menu id -> (command, value) (unit-tested)."""
    if item_id == ID_SHOW:
        return 'show', None
    if item_id == ID_AUTOSYNC:
        return 'auto_sync', not state.get('auto_sync')
    if item_id == ID_STARTUP:
        return 'start_with_windows', not state.get('start_with_windows')
    if item_id == ID_UPDATES:
        return ('open_update', None) if state.get('update_latest') else ('check_updates', None)
    if item_id == ID_EXIT:
        return 'exit', None
    if item_id in ID_POWER:
        return 'power_profile', ID_POWER[item_id]
    return None


class Tray:
    def __init__(self, icon_path: str, state_fn: Callable[[], dict],
                 on_command: Callable[[str, object], None], uid: int = 1):
        self.icon_path = str(icon_path)
        self.state_fn = state_fn
        self.on_command = on_command
        self.uid = uid
        self.hwnd = None
        self.visible = False
        self.error: str | None = None
        self._hicon = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._proc = WNDPROC(self._wndproc)       # keep a reference for the lifetime of the window
        self._taskbar_msg = 0
        self._info: tuple[str, str] | None = None
        self._menu_open = False
        self._last_select = -1.0

    # ---- any thread -------------------------------------------------------------------------
    def start(self, timeout: float = 3.0) -> bool:
        if self._thread is not None:
            return self.hwnd is not None
        self._thread = threading.Thread(target=self._run, name='atlasmusic-tray', daemon=True)
        self._thread.start()
        self._ready.wait(timeout)
        return self.hwnd is not None

    def notify(self, title: str, text: str) -> bool:
        if not self.hwnd or not self.visible:
            return False
        self._info = (str(title)[:63], str(text)[:255])
        return bool(_u.PostMessageW(self.hwnd, WM_APP_NOTIFY, 0, 0))

    def stop(self, timeout: float = 2.0) -> None:
        if self.hwnd:
            _u.PostMessageW(self.hwnd, WM_APP_QUIT, 0, 0)
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout)

    # ---- tray thread ------------------------------------------------------------------------
    def _run(self) -> None:
        try:
            hinst = _k.GetModuleHandleW(None)
            wc = WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
            wc.lpfnWndProc = self._proc
            wc.hInstance = hinst
            wc.lpszClassName = CLASS_NAME
            _u.RegisterClassExW(ctypes.byref(wc))          # fails harmlessly if already registered
            self._taskbar_msg = _u.RegisterWindowMessageW('TaskbarCreated')
            cx, cy = _u.GetSystemMetrics(SM_CXSMICON), _u.GetSystemMetrics(SM_CYSMICON)
            self._hicon = _u.LoadImageW(None, self.icon_path, IMAGE_ICON, cx, cy, LR_LOADFROMFILE)
            if not self._hicon:
                log.warning('tray icon file could not be loaded')
            self.hwnd = _u.CreateWindowExW(0, CLASS_NAME, 'Atlas Music tray', 0, 0, 0, 0, 0,
                                           None, None, hinst, None)
            if not self.hwnd:
                self.error = 'CreateWindowExW failed (%d)' % ctypes.get_last_error()
                log.error('tray: %s', self.error)
                return
            self._add()
        finally:
            self._ready.set()
        msg = MSG()
        while _u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            _u.TranslateMessage(ctypes.byref(msg))
            _u.DispatchMessageW(ctypes.byref(msg))
        self.hwnd = None

    def _nim(self, op: int, flags: int = 0, info=None) -> bool:
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd, nid.uID, nid.uFlags = self.hwnd, self.uid, flags
        nid.uCallbackMessage = WM_APP_TRAY
        nid.hIcon = self._hicon
        nid.szTip = TIP
        nid.uVersion = NOTIFYICON_VERSION_4
        if info is not None:
            nid.szInfoTitle, nid.szInfo = info
            nid.dwInfoFlags = NIIF_INFO | NIIF_RESPECT_QUIET_TIME
        return bool(_sh.Shell_NotifyIconW(op, ctypes.byref(nid)))

    def _add(self) -> None:
        flags = NIF_MESSAGE | NIF_ICON | NIF_TIP | NIF_SHOWTIP
        ok = self._nim(NIM_ADD, flags) or self._nim(NIM_MODIFY, flags)
        if ok:
            self._nim(NIM_SETVERSION)
            _u.KillTimer(self.hwnd, RETRY_TIMER)
        else:
            _u.SetTimer(self.hwnd, RETRY_TIMER, 2000, None)    # shell not ready yet (sign-in): retry
        self.visible = ok

    def _emit(self, name: str, value=None) -> None:
        try:
            self.on_command(name, value)
        except Exception:
            log.exception('tray command %s failed', name)

    def _show_menu(self) -> None:
        if self._menu_open:
            return
        self._menu_open = True
        try:
            state = self.state_fn() or {}
        except Exception:
            state = {}
        menus = []

        def build(items):
            h = _u.CreatePopupMenu()
            menus.append(h)
            for item_id, label, flags, children in items:
                if flags & MF_POPUP:
                    sub = build(children)
                    _u.AppendMenuW(h, MF_POPUP, sub, label)
                    for cid, _l, cflags, _c in children:
                        if cflags & MF_CHECKED:
                            _u.CheckMenuRadioItem(sub, min(ID_POWER), max(ID_POWER), cid, 0)
                elif flags & MF_SEPARATOR:
                    _u.AppendMenuW(h, MF_SEPARATOR, 0, None)
                else:
                    _u.AppendMenuW(h, flags, item_id, label)
            return h
        try:
            root = build(build_menu_items(state))
            pt = wintypes.POINT()
            _u.GetCursorPos(ctypes.byref(pt))
            _u.SetForegroundWindow(self.hwnd)       # required so the menu closes on outside click
            chosen = _u.TrackPopupMenuEx(root, TPM_RIGHTBUTTON | TPM_RETURNCMD | TPM_NONOTIFY | TPM_BOTTOMALIGN,
                                         pt.x, pt.y, self.hwnd, None)
            _u.PostMessageW(self.hwnd, WM_NULL, 0, 0)
        finally:
            _u.DestroyMenu(menus[0]) if menus else None   # destroys submenus too
            self._menu_open = False
        cmd = command_for(int(chosen or 0), state)
        if cmd:
            self._emit(*cmd)

    def _wndproc(self, hwnd, msg, wparam, lparam):
        try:
            if msg == WM_APP_TRAY:
                ev = lparam & 0xFFFF
                if ev in (NIN_SELECT, NIN_KEYSELECT, WM_LBUTTONUP):
                    now = time.perf_counter()
                    if now - self._last_select > 0.3:
                        self._emit('show')
                    self._last_select = now
                elif ev in (WM_CONTEXTMENU, WM_RBUTTONUP):
                    self._show_menu()
                return 0
            if self._taskbar_msg and msg == self._taskbar_msg:   # Explorer restarted
                self.visible = False
                self._add()
                return 0
            if msg == WM_TIMER and wparam == RETRY_TIMER:
                if self.visible:
                    _u.KillTimer(hwnd, RETRY_TIMER)
                else:
                    self._add()
                return 0
            if msg == WM_APP_NOTIFY:
                if self.visible and self._info:
                    self._nim(NIM_MODIFY, NIF_INFO, self._info)
                return 0
            if msg == WM_QUERYENDSESSION:
                return 1
            if msg == WM_ENDSESSION:
                if wparam:
                    self._emit('endsession')
                return 0
            if msg == WM_APP_QUIT:
                _u.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                _u.KillTimer(hwnd, RETRY_TIMER)
                if self.visible:
                    self._nim(NIM_DELETE)
                self.visible = False
                if self._hicon:
                    _u.DestroyIcon(self._hicon)
                    self._hicon = None
                _u.PostQuitMessage(0)
                return 0
        except Exception:
            log.exception('tray wndproc failed')
        return _u.DefWindowProcW(hwnd, msg, wparam, lparam)
