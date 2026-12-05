"""Window controller: modes (full/mini), always-on-top, minimize/close, and WebView2 hardening.

All window operations run on one serial worker thread so a bridge call never blocks for long and
never runs on the GUI thread. Geometry is computed in physical pixels from the window's own DPI
(same source pywebview uses: GetDpiForWindow), so mini mode lands correctly on scaled displays.

Navigation lock (WebView2 via pywebview's WinForms backend, `window.native` = BrowserForm):
* `NavigationStarting` (main frame) and `FrameNavigationStarting`: cancel anything whose origin is
  not exactly the local pywebview HTTP server origin (scheme http, host 127.0.0.1, port). This also
  stops external protocol launches (mailto:, ms-settings: ...), which go through NavigationStarting.
* `NewWindowRequested`: pywebview already marks it handled; with
  OPEN_EXTERNAL_LINKS_IN_BROWSER=False it calls load_url(), which our NavigationStarting cancels.
* `PermissionRequested`: deny everything (camera, mic, geolocation, notifications, clipboard...).
* `ContentLoading`: a *new document* is starting -> reset the ready signal (see delivery.py).
* Settings: zoom/pinch-zoom, password autosave, autofill off; context menu + accelerator keys +
  devtools only with STARLYRICS_DEBUG=1 (pywebview sets those from `debug`).
"""
from __future__ import annotations

import collections
import logging
import queue
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit

from . import winutil
from .delivery import EventHub
from .settings import SettingsStore

log = logging.getLogger('starlyrics.window')

FULL_SIZE = (1100, 700)
MINI_SIZE = (460, 260)
MIN_SIZE = (420, 240)          # must not exceed MINI_SIZE or SetWindowPos gets clamped
MINI_MARGIN = 16
BACKGROUND = '#08080D'
OP_TIMEOUT = 3.0


def origin_of(url: str) -> tuple[str, str, int] | None:
    try:
        u = urlsplit(url)
        if u.scheme not in ('http', 'https') or not u.hostname:
            return None
        port = u.port or (443 if u.scheme == 'https' else 80)
        return u.scheme, u.hostname.lower(), port
    except Exception:
        return None


def is_allowed_navigation(uri: str, app_origin: tuple[str, str, int] | None) -> bool:
    """Exact origin match only. Fails closed."""
    if not app_origin or not isinstance(uri, str):
        return False
    return origin_of(uri) == app_origin


class WindowController:
    def __init__(self, settings: SettingsStore, hub: EventHub, *, debug: bool = False,
                 on_fatal: Callable[[str], None] | None = None):
        # audio gate (App): called with a WindowState snapshot on enter/exit and every 0.75 s
        self.on_audio_state: Callable[[dict], None] | None = None
        self.on_external_mode: Callable[[str], None] | None = None    # OS left fullscreen (Bridge)
        self.on_closing: Callable[[], None] | None = None             # App: stop producers (GUI thread)
        self.allow_close: Callable[[], bool] | None = None            # App: False -> close minimizes
        self._prev_windowed = 'full'
        self._fs_watch_gen = 0
        self._settings = settings
        self._hub = hub
        self._debug = debug
        self._on_fatal = on_fatal
        self.window = None
        self._hwnd = 0
        self._full_rect: tuple[int, int, int, int] | None = None
        self._mode = settings.get('mode')
        self._app_origin: tuple[str, str, int] | None = None
        self._ops: queue.Queue = queue.Queue()
        self._closing = False
        self.blocked_navigations: collections.deque = collections.deque(maxlen=100)   # bounded
        self.mode_log: collections.deque = collections.deque(maxlen=100)   # (source, mode)   # scheme://host only (no paths/queries logged)
        self.content_loads = 0
        self.rounded_corners = False
        self.core_ready = threading.Event()
        self.core_failed: str | None = None
        self._worker = threading.Thread(target=self._work, name='starlyrics-window', daemon=True)
        self._worker.start()

    # ---- serial worker -------------------------------------------------------------------------
    def _work(self) -> None:
        while True:
            fn, box, done = self._ops.get()
            if fn is None:
                return
            try:
                box.append(fn())
            except Exception as e:
                log.error('window op failed: %s', type(e).__name__)
                box.append(False)
            finally:
                done.set()

    def _run(self, fn: Callable[[], Any], timeout: float = OP_TIMEOUT) -> Any:
        box: list = []
        done = threading.Event()
        self._ops.put((fn, box, done))
        if not done.wait(timeout):
            log.error('window op timed out')
            return False
        return box[0] if box else False

    def shutdown(self) -> None:
        self._ops.put((None, None, None))

    # ---- attach to pywebview window ------------------------------------------------------------
    def attach(self, window) -> None:
        self.window = window
        self._mode = self._settings.get('mode')   # settings are loaded by now
        window.events.before_show += self._on_before_show     # GUI thread, synchronous
        window.events.shown += self._on_shown                 # worker thread
        window.events.closing += self._on_closing             # GUI thread, synchronous

    @property
    def hwnd(self) -> int:
        return self._hwnd

    @property
    def mode(self) -> str:
        return self._mode

    def _on_before_show(self, window) -> None:
        form = window.native
        try:
            self._hwnd = int(form.Handle.ToInt64())
            self.rounded_corners = winutil.round_corners(self._hwnd)
        except Exception:
            log.exception('could not read window handle')
        wv = getattr(form, 'webview', None)
        if wv is None:
            log.error('WebView2 control missing (renderer is not edgechromium)')
            return
        wv.NavigationStarting += self._on_navigation_starting
        wv.CoreWebView2InitializationCompleted += self._on_core_ready

    def _on_shown(self, window) -> None:
        # Apply the persisted mode/on-top once the window exists.
        # Fire-and-forget: never block a pywebview event thread on the window worker.
        # (pywebview sizes the frameless form before removing the border, so it ends up ~14x47 px
        # smaller than requested; full mode is re-applied to get exactly FULL_SIZE, keeping the centre.)
        op = (lambda: self._apply_mode('mini')) if self._mode == 'mini' else self._apply_initial_full
        self._ops.put((op, [], threading.Event()))

    def _apply_initial_full(self) -> bool:
        if not self._hwnd or not winutil.IS_WINDOWS:
            return False
        scale = winutil.dpi_scale(self._hwnd)
        x, y, w, h = winutil.window_rect(self._hwnd)
        wx, wy, ww, wh = winutil.work_area(self._hwnd)
        nw, nh = min(int(FULL_SIZE[0] * scale), ww), min(int(FULL_SIZE[1] * scale), wh)
        nx = max(wx, min(x + (w - nw) // 2, wx + ww - nw))
        ny = max(wy, min(y + (h - nh) // 2, wy + wh - nh))
        return winutil.set_window_pos(self._hwnd, nx, ny, nw, nh)

    def _on_closing(self, window):
        # A8: X / Alt+F4 / window.close minimize to the taskbar; only a real exit (tray Exit, session
        # end, uninstaller) closes. Returning False cancels pywebview's close.
        if self.allow_close is not None and not self.allow_close():
            if winutil.IS_WINDOWS and self._hwnd:
                winutil.user32.ShowWindow(self._hwnd, 6)      # SW_MINIMIZE (GUI thread, synchronous)
            log.info('close requested -> minimized to the taskbar')
            return False
        self._closing = True
        self._fs_watch_gen += 1
        if self.on_closing:
            try:
                self.on_closing()
            except Exception as e:
                log.error('on_closing hook failed: %s', type(e).__name__)

    @property
    def closing(self) -> bool:
        return self._closing

    # ---- WebView2 hooks (GUI thread; keep them tiny and exception-proof) -----------------------
    def _origin(self) -> tuple[str, str, int] | None:
        if self._app_origin is None and self.window is not None:
            real = getattr(self.window, 'real_url', None)
            if real:
                self._app_origin = origin_of(real)
                if self._app_origin and self._app_origin[1] not in ('127.0.0.1', 'localhost'):
                    log.error('app URL is not loopback; navigation lock will block everything')
                    self._app_origin = ('-', '-', -1)
        return self._app_origin

    def _block(self, uri: str) -> None:
        o = urlsplit(uri) if isinstance(uri, str) else None
        tag = f'{o.scheme}://{o.hostname or ""}' if o else '?'
        self.blocked_navigations.append(tag)
        log.warning('blocked navigation to %s', tag)

    def _on_navigation_starting(self, sender, args) -> None:
        try:
            uri = str(args.Uri)
            if not is_allowed_navigation(uri, self._origin()):
                args.Cancel = True
                self._block(uri)
        except Exception:
            try:
                args.Cancel = True   # fail closed
            except Exception:
                pass
            log.exception('navigation check failed; navigation cancelled')

    def _on_new_window(self, sender, args) -> None:
        try:
            args.Handled = True
            self._block(str(args.Uri))
        except Exception:
            log.exception('new-window handler failed')

    def _on_permission(self, sender, args) -> None:
        try:
            from Microsoft.Web.WebView2.Core import CoreWebView2PermissionState  # type: ignore
            args.State = CoreWebView2PermissionState.Deny
            log.warning('denied permission request %s', str(args.PermissionKind))
        except Exception:
            log.exception('permission handler failed')

    def _on_external_scheme(self, sender, args) -> None:
        try:
            args.Cancel = True
            self._block(str(args.Uri))
        except Exception:
            log.exception('external scheme handler failed')

    def _on_content_loading(self, sender, args) -> None:
        self.content_loads += 1
        self._hub.reset()

    def _on_core_ready(self, sender, args) -> None:
        try:
            if not args.IsSuccess:
                self.core_failed = str(args.InitializationException)
                log.error('WebView2 initialization failed: %s', self.core_failed[:300])
                if self._on_fatal:
                    threading.Thread(target=self._on_fatal, args=('webview2_init',), daemon=True).start()
                return
            core = sender.CoreWebView2
            core.NewWindowRequested += self._on_new_window
            core.FrameNavigationStarting += self._on_navigation_starting
            core.ContentLoading += self._on_content_loading
            core.PermissionRequested += self._on_permission
            try:
                core.LaunchingExternalUriScheme += self._on_external_scheme
            except Exception:
                log.info('LaunchingExternalUriScheme not available in this WebView2 SDK')
            s = core.Settings
            for prop, value in (('IsZoomControlEnabled', False), ('IsPinchZoomEnabled', False),
                                ('IsPasswordAutosaveEnabled', False), ('IsGeneralAutofillEnabled', False),
                                ('IsSwipeNavigationEnabled', False),
                                ('AreDefaultContextMenusEnabled', self._debug),
                                ('AreBrowserAcceleratorKeysEnabled', self._debug),
                                ('AreDevToolsEnabled', self._debug)):
                try:
                    setattr(s, prop, value)
                except Exception:
                    log.info('WebView2 setting %s unavailable', prop)
        except Exception:
            log.exception('WebView2 hardening hooks failed')
        finally:
            self.core_ready.set()

    # ---- window operations (public, called from bridge threads) --------------------------------
    def set_mode(self, mode: str) -> bool:
        return bool(self._run(lambda: self._apply_mode(mode)))

    def set_on_top(self, on_top: bool) -> bool:
        if self._mode == 'fullscreen':
            return True     # preference is saved; applied when fullscreen ends
        return bool(self._run(lambda: self._apply_on_top(on_top)))

    def minimize(self) -> bool:
        def op():
            self.window.minimize()
            return True
        return bool(self._run(op))

    def request_close(self) -> None:
        def later():
            time.sleep(0.15)    # let the bridge response reach JS first
            try:
                if self.window is not None:
                    self.window.destroy()
            except Exception as e:
                log.error('destroy failed: %s', type(e).__name__)
        threading.Thread(target=later, name='starlyrics-close', daemon=True).start()

    # ---- implementation (worker thread) --------------------------------------------------------
    def _apply_on_top(self, on_top: bool) -> bool:
        # Deliberately NOT `window.on_top = x`: pywebview sets the WinForms TopMost property from the
        # calling (worker) thread without Invoke; pythonnet keeps the GIL during that property set
        # while Windows SendMessage()s the GUI thread, which needs the GIL -> deadlock (observed).
        # Instead: set TopMost on the GUI thread via Control.Invoke (a .NET *method* call, during which
        # pythonnet releases the GIL - same path pywebview uses for minimize/evaluate_js), so the
        # WinForms property stays in sync; verify with Win32 and fall back to SetWindowPos.
        if not self._hwnd or not winutil.IS_WINDOWS:
            return False
        form = getattr(self.window, 'native', None)
        if form is not None:
            try:
                from System import Action  # type: ignore  (pythonnet, loaded by pywebview)

                def set_on_gui():
                    form.TopMost = on_top
                form.Invoke(Action(set_on_gui))
            except Exception as e:
                log.warning('TopMost via Invoke failed: %s', type(e).__name__)
        if self._wait_topmost(on_top):
            return True
        winutil.set_topmost(self._hwnd, on_top)
        return self._wait_topmost(on_top)

    def _wait_topmost(self, on_top: bool, timeout: float = 0.5) -> bool:
        end = time.monotonic() + timeout
        while True:
            if winutil.is_topmost(self._hwnd) == on_top:
                return True
            if time.monotonic() >= end:
                log.warning('topmost state did not apply (wanted %s)', on_top)
                return False
            time.sleep(0.02)

    # ---- fullscreen (PROTOCOL v1.1 §B) ---------------------------------------------------------
    def _form_fullscreen(self) -> bool:
        return bool(getattr(getattr(self.window, 'native', None), 'is_fullscreen', False))

    def _toggle_fullscreen(self) -> None:
        # pywebview marshals this onto the GUI thread with Control.Invoke (GIL released meanwhile).
        self.window.toggle_fullscreen()

    def _enter_fullscreen(self) -> bool:
        hwnd = self._hwnd
        if self._mode == 'fullscreen' and self._form_fullscreen():
            return True
        if winutil.user32.IsIconic(hwnd):
            winutil.user32.ShowWindow(hwnd, winutil.SW_RESTORE)
        if self._mode == 'full':
            self._full_rect = winutil.window_rect(hwnd)
        if self._mode in ('full', 'mini'):
            self._prev_windowed = self._mode
        self._apply_on_top(False)      # a topmost fullscreen window would trap Alt-Tab
        if not self._form_fullscreen():
            self._toggle_fullscreen()
        ok = self._form_fullscreen()
        if ok:
            self._mode = 'fullscreen'
            self._start_fs_watch()
            self._notify_audio()
        return ok

    def _exit_fullscreen(self) -> None:
        self._fs_watch_gen += 1
        if self._form_fullscreen():
            self._toggle_fullscreen()            # pywebview restores the pre-fullscreen bounds
        winutil.round_corners(self._hwnd)        # pywebview resets the corner preference on exit
        self._mode = self._prev_windowed
        self._notify_audio()

    def audio_window_state(self) -> dict:
        """What the audio gate needs (SEC-16/SEC-19). Win32 reads only; safe off the GUI thread."""
        hwnd = self._hwnd
        st = {'fullscreen': self._mode == 'fullscreen', 'visible': False, 'iconic': True,
              'foreground': False, 'locked': False}
        if not hwnd or not winutil.IS_WINDOWS:
            return st
        st['visible'] = bool(winutil.user32.IsWindowVisible(hwnd))
        st['iconic'] = bool(winutil.user32.IsIconic(hwnd))
        st['foreground'] = winutil.is_foreground(hwnd)
        st['locked'] = winutil.session_locked()
        return st

    def _notify_audio(self) -> None:
        if self.on_audio_state:
            try:
                self.on_audio_state(self.audio_window_state())
            except Exception as e:
                log.error('audio gate failed: %s', type(e).__name__)

    def _start_fs_watch(self) -> None:
        self._fs_watch_gen += 1
        gen = self._fs_watch_gen

        def watch():
            while gen == self._fs_watch_gen and not self._closing:
                time.sleep(0.75)
                if gen != self._fs_watch_gen:
                    return
                self._ops.put((lambda: self._check_fullscreen(gen), [], threading.Event()))
        threading.Thread(target=watch, name='starlyrics-fswatch', daemon=True).start()

    def fullscreen_consistent(self) -> bool:
        hwnd = self._hwnd
        if winutil.user32.IsIconic(hwnd):
            return True                       # minimised (e.g. Win+M) is still fullscreen when restored
        if not self._form_fullscreen():
            return False
        x, y, w, h = winutil.window_rect(hwnd)
        mx, my, mw, mh = winutil.monitor_rect(hwnd)
        return x <= mx and y <= my and x + w >= mx + mw and y + h >= my + mh

    def _check_fullscreen(self, gen: int) -> bool:
        if gen != self._fs_watch_gen or self._mode != 'fullscreen':
            return True
        if self.fullscreen_consistent():
            self._notify_audio()          # periodic gate: minimize / hide / lock / focus
            return True
        target = self._prev_windowed
        log.warning('window left fullscreen outside the app; switching to %s', target)
        self.mode_log.append(('external', target))
        self._apply_mode(target)
        if self.on_external_mode:
            self.on_external_mode(target)
        return True

    def _apply_mode(self, mode: str) -> bool:
        if mode not in ('full', 'mini', 'fullscreen') or not self._hwnd or not winutil.IS_WINDOWS:
            return False
        if mode == 'fullscreen':
            return self._enter_fullscreen()
        if self._mode == 'fullscreen' or self._form_fullscreen():
            self._exit_fullscreen()
        hwnd = self._hwnd
        if winutil.user32.IsIconic(hwnd):
            winutil.user32.ShowWindow(hwnd, winutil.SW_RESTORE)
        scale = winutil.dpi_scale(hwnd)
        wx, wy, ww, wh = winutil.work_area(hwnd)
        if mode == 'mini':
            if self._mode == 'full':
                self._full_rect = winutil.window_rect(hwnd)
            w, h = int(MINI_SIZE[0] * scale), int(MINI_SIZE[1] * scale)
            m = int(MINI_MARGIN * scale)
            x, y = wx + ww - w - m, wy + wh - h - m
            ok = winutil.set_window_pos(hwnd, x, y, w, h)
            on_top_ok = self._apply_on_top(True)
        else:
            rect = self._full_rect
            if rect is None or not self._rect_visible(rect, (wx, wy, ww, wh)):
                w = min(int(FULL_SIZE[0] * scale), ww)
                h = min(int(FULL_SIZE[1] * scale), wh)
                rect = (wx + (ww - w) // 2, wy + (wh - h) // 2, w, h)
            ok = winutil.set_window_pos(hwnd, *rect)
            on_top_ok = self._apply_on_top(bool(self._settings.persisted()['always_on_top']))
        self._mode = mode
        return ok and on_top_ok

    @staticmethod
    def _rect_visible(rect, area) -> bool:
        x, y, w, h = rect
        ax, ay, aw, ah = area
        # at least 100x50 px of the title area must be on the current work area
        return (x + w - 100 > ax and x + 100 < ax + aw and y + 50 > ay and y < ay + ah - 50
                and w > 0 and h > 0)
