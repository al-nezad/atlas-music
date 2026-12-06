"""Atlas Music entry point (run.py -> app.main.main()).

Environment:
  ATLASMUSIC_DEBUG=1         pywebview debug: devtools, context menu, accelerator keys, verbose log
  ATLASMUSIC_SELFTEST=1      run automated checks against the real window, then exit (see selftest.py)
  ATLASMUSIC_FAKE_SERVICE=1  use the fixture-replaying fake service instead of backend.service
  ATLASMUSIC_DATA_DIR=<dir>  redirect settings/cache/log (tests, self-test)
"""
from __future__ import annotations

import os as _os

# Memory: OpenBLAS (pulled in by numpy in backend audio/autosync) commits a ~32 MB buffer per
# thread at import time - ~750 MB private on a 24-thread CPU. Our numpy work (FFT/envelopes on
# small buffers) gains nothing from BLAS threads. Must be set before numpy is first imported;
# setdefault keeps an explicit user/env override. Torch (CUDA) is unaffected.
_os.environ.setdefault('OPENBLAS_NUM_THREADS', '2')

import logging
import logging.handlers
import os
import sys
import threading
import time
from typing import Any

from . import APP_NAME, WINDOW_TITLE, __version__, winutil
from .audio_ctl import AudioController
from .autosync_ctl import AutoSyncSwitch
from .bridge import Bridge
from .hardening import HardeningError, TeardownRaceFilter, TruncatingFilter, install_all, make_server_class
from .delivery import EventHub
from . import startup
from .paths import FRONTEND_INDEX, ICON_FILE, app_version, resolve_paths
from .track_offsets import OffsetTracker, TrackOffsets
from .tray import Tray
from .updater import Updater, is_release_url
from .settings import SettingsStore
from .window import BACKGROUND, FULL_SIZE, MIN_SIZE, MINI_SIZE, WindowController

log = logging.getLogger('atlasmusic')

MUTEX_NAME = 'Local\\AtlasMusic.SingleInstance.v1'
MIN_WEBVIEW2 = '86.0.622.0'
READY_WATCHDOG_S = 30.0

MSG_NO_WEBVIEW2 = (
    'Atlas Music needs the Microsoft Edge WebView2 Runtime, which was not found on this PC.\n\n'
    'Install it from Microsoft ("Evergreen WebView2 Runtime"), then start Atlas Music again.')
MSG_WEBVIEW2_INIT = (
    'Atlas Music could not start its display (WebView2 failed to initialize).\n\n'
    'Try restarting the PC or repairing "Microsoft Edge WebView2 Runtime" in Apps & features.')
MSG_NOT_READY = (
    'Atlas Music started but its display did not finish loading.\n\n'
    'Details were written to the log file:\n')
MSG_BLOCKED = (
    'Atlas Music is already running or blocked.\n\n'
    "Another program holds Atlas Music's single-instance lock, but no Atlas Music window was found. "
    'Close other copies (Task Manager) or sign out and back in, then try again.')
MSG_FRONTEND_MISSING = 'Atlas Music is incomplete: the frontend files are missing.\n\nReinstall the app.'


def mutex_name(selftest: bool = False) -> str:
    """The installer's AppMutex is MUTEX_NAME (real installs). Test isolation: a self-test gets its own
    name, and a redirected data dir (ATLASMUSIC_DATA_DIR: tests, smoke test, benchmarks) is its own
    instance namespace, so it never collides with the user's running app."""
    if selftest:
        return MUTEX_NAME + '.selftest.%d' % os.getpid()
    data = os.environ.get('ATLASMUSIC_DATA_DIR')
    if data:
        import hashlib
        return MUTEX_NAME + '.data-' + hashlib.sha1(os.path.normcase(os.path.abspath(data)).encode()).hexdigest()[:12]
    return MUTEX_NAME


def _env_flag(name: str) -> bool:
    return os.environ.get(name, '').strip() in ('1', 'true', 'yes', 'on')


def _guard_std_streams() -> None:
    # pythonw.exe: sys.stdout / sys.stderr are None; some libraries write to them unconditionally.
    for name in ('stdout', 'stderr'):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, 'w', encoding='utf-8'))


def setup_logging(log_file, debug: bool) -> None:
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if debug else logging.INFO)
    try:
        fh = logging.handlers.RotatingFileHandler(log_file, maxBytes=512 * 1024, backupCount=3,
                                                  encoding='utf-8', delay=True)
        fh.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(name)s [%(threadName)s] %(message)s'))
        fh.addFilter(TruncatingFilter())      # SEC-08: no multi-MB records from page-supplied strings
        root.addHandler(fh)
    except Exception:
        pass
    if debug:
        root.addHandler(logging.StreamHandler(sys.stderr))
    logging.getLogger('pywebview').setLevel(logging.DEBUG if debug else logging.WARNING)


def load_service_class(fake: bool):
    if fake:
        from .fake_service import FakeLyricsService
        return FakeLyricsService
    from backend.service import LyricsService  # lazy: backend is owned by another agent
    return LyricsService


class App:
    def __init__(self, *, debug: bool, selftest: bool, fake: bool):
        self.debug, self.selftest, self.fake = debug, selftest, fake
        self.paths = resolve_paths()
        self.paths.ensure()
        self.settings = SettingsStore(self.paths.settings_file)
        self.hub = EventHub()
        self.service: Any = None
        self.bridge = Bridge(self.hub, self.settings, lambda: self.service)
        self.wctrl = WindowController(self.settings, self.hub, debug=debug, on_fatal=self._fatal)
        self.bridge.set_window_ops(self.wctrl)
        self.audio = AudioController(self.hub.emit)
        # SEC-16/19 gate (+ A8: no beat capture on the battery profile)
        self.wctrl.on_audio_state = lambda st: self.audio.apply(
            dict(st, battery=self.settings.get('power_profile') == 'battery'))
        self.autosync = AutoSyncSwitch(lambda: self.service, lambda: self.settings.get('auto_sync'),
                                       winutil.session_locked)
        self.version = app_version()
        self.hub.app_version = self.version
        self.bridge.on_setting_changed = self._setting_changed
        self.bridge.open_release_page = self.open_release_page
        self.updater = Updater(self.version, on_change=self._update_changed)
        # Per-track manual offset (LRCLIB id + duration bucket), %APPDATA%\AtlasMusic\track_offsets.json
        self.offsets = TrackOffsets(self.paths.roaming_dir / 'track_offsets.json')
        self.offset_tracker = OffsetTracker(self.offsets, self._apply_track_offset)
        self.hub.observer = self.offset_tracker.on_event
        self.tray: Tray | None = None
        self._exiting = False
        self._visible: bool | None = None
        self._opener = os.startfile
        self.wctrl.allow_close = lambda: self._exiting or winutil.shutting_down()
        self.settings.on_save_error = self._settings_save_failed
        self.wctrl.on_external_mode = self.bridge.mode_changed_externally
        self.window = None
        self._shutdown_done = False
        self._fatal_shown = False

    # ---- lifecycle -----------------------------------------------------------------------------
    def start_service(self) -> None:
        try:
            cls = load_service_class(self.fake)
        except Exception as e:
            log.error('lyrics backend unavailable: %s: %s', type(e).__name__, str(e)[:200])
            self.hub.emit('app.state', {'status': 'error', 'message': 'Lyrics engine is not available.'})
            self.hub.emit('app.error', {'code': 'BACKEND_UNAVAILABLE',
                                        'message': 'Lyrics engine is not available.', 'recoverable': False})
            return
        try:
            self.service = cls(self.hub.emit, self.paths.cache_dir)
            self.service.start()
            log.info('lyrics service started (%s)', cls.__name__)
            self.autosync.start()
        except Exception as e:
            log.exception('lyrics service failed to start: %s', type(e).__name__)
            self.service = None
            self.hub.emit('app.state', {'status': 'error', 'message': 'Lyrics engine failed to start.'})

    def shutdown(self) -> None:
        if self._shutdown_done:
            return
        self._shutdown_done = True
        log.info('shutting down')
        self.audio.stop('shutdown')
        self.autosync.stop()
        if self.tray is not None:
            self.tray.stop()
        self.hub.stop()
        svc, self.service = self.service, None
        if svc is not None:
            t = threading.Thread(target=self._stop_service, args=(svc,), daemon=True)
            t.start()
            t.join(3.0)
            if t.is_alive():
                log.error('service.stop() did not return within 3 s')
        self.settings.flush()
        self.wctrl.shutdown()

    def _guarded_eval(self, script: str):
        # Never touch WebView2 once the window is closing (it is disposed right after).
        if self.wctrl.closing or self._shutdown_done:
            return None
        return self.window.evaluate_js(script)

    def _on_window_closing(self) -> None:
        """GUI thread, synchronous, before the WebView2 control is disposed: stop every producer
        that could call evaluate_js, then stop capture off the GUI thread (stop() may join ~1 s)."""
        log.info('window closing (mode %s)', self.wctrl.mode)
        self.hub.stop()                     # drops queued events + pulse slot; senders exit
        self.autosync.stop()

        def stop_capture():
            self.audio.stop('window closing')
            try:
                svc = self.service
                fn = getattr(svc, 'set_auto_sync', None)
                if fn is not None:
                    fn(False)
            except Exception:
                pass
        threading.Thread(target=stop_capture, name='atlasmusic-closing', daemon=True).start()

    # ---- A8: settings side effects, tray, updates, lifecycle -----------------------------------
    def _call_service(self, method: str, *args) -> bool:
        svc = self.service
        fn = getattr(svc, method, None) if svc is not None else None
        if fn is None:
            return False
        try:
            fn(*args)
            return True
        except Exception as e:
            log.warning('service.%s failed: %s', method, type(e).__name__)
            return False

    def _apply_track_offset(self, value: int) -> None:
        if self.settings.get('offset_ms') == value:
            return
        try:
            self.settings.update('offset_ms', value)
        except Exception:
            return
        self.hub.emit('settings.changed', self.settings.snapshot())

    def _setting_changed(self, key: str, value) -> None:
        if key == 'offset_ms':
            self.offset_tracker.on_user_offset(value)
        elif key == 'auto_sync':
            self.autosync.refresh()
        elif key == 'power_profile':
            self._call_service('set_power_profile', value)
            self.wctrl._ops.put((self.wctrl._notify_audio, [], threading.Event()))   # re-evaluate beat gate
        elif key == 'start_with_windows':
            startup.set_enabled_async(bool(value), done=lambda ok, err: self._startup_done(bool(value), ok, err))
        elif key == 'check_updates' and value:
            self.updater.check()

    def _startup_done(self, want: bool, ok: bool, err) -> None:
        if ok:
            log.info('start with Windows %s', 'enabled' if want else 'disabled')
            return
        log.warning('start with Windows could not be changed: %s', err)
        try:
            self.settings.update('start_with_windows', startup.is_enabled())
        except Exception:
            pass
        self.hub.emit('settings.changed', self.settings.snapshot())
        self.hub.emit('app.error', {'code': 'STARTUP_SHORTCUT_FAILED', 'recoverable': True,
                                    'message': 'Could not change "Start with Windows".'})

    def reconcile_startup(self) -> None:
        """The Startup-folder shortcut is the truth (the installer task or the user may have changed it)."""
        try:
            actual = startup.is_enabled()
            if actual != self.settings.get('start_with_windows'):
                self.settings.update('start_with_windows', actual)
        except Exception as e:
            log.warning('startup reconcile failed: %s', type(e).__name__)

    def _update_changed(self, info: dict) -> None:
        payload = self.updater.payload()
        if payload:
            self.hub.emit('app.update', payload)
        if info.get('manual') and self.tray is not None:
            if info['state'] == 'available':
                self.tray.notify('Atlas Music', 'Update available: v%s' % info['latest'])
            elif info['state'] == 'none':
                self.tray.notify('Atlas Music', "You're up to date (v%s)." % self.version)
            else:
                self.tray.notify('Atlas Music', "Couldn't check for updates right now.")

    def open_release_page(self) -> bool:
        """Opens only the URL our own update check found (never one from the page)."""
        p = self.updater.payload()
        url = p and p.get('url')
        if not url or not is_release_url(url):
            return False
        self._opener(url)
        log.info('opened release page')
        return True

    def tray_state(self) -> dict:
        s = self.settings.snapshot()
        p = self.updater.payload()
        return {'auto_sync': s.get('auto_sync'), 'power_profile': s.get('power_profile'),
                'start_with_windows': s.get('start_with_windows'),
                'update_latest': p['latest'] if p else None}

    def _tray_command(self, name: str, value) -> None:
        if name == 'show':
            self.show_window()
        elif name in ('auto_sync', 'power_profile', 'start_with_windows'):
            threading.Thread(target=self.bridge.apply_setting, args=(name, value), daemon=True).start()
        elif name == 'check_updates':
            self.updater.check(manual=True)
        elif name == 'open_update':
            self.open_release_page()
        elif name in ('exit', 'endsession'):
            log.info('exit requested (%s)', name)
            self.request_exit()

    def start_tray(self) -> bool:
        self.tray = Tray(str(ICON_FILE), self.tray_state, self._tray_command)
        ok = self.tray.start()
        if not ok:
            log.warning('tray icon unavailable: %s', self.tray.error)
        return ok

    def show_window(self) -> None:
        hwnd = self.wctrl.hwnd
        if not hwnd:
            return
        if winutil.user32.IsIconic(hwnd):
            winutil.user32.ShowWindow(hwnd, 9)     # SW_RESTORE
        else:
            winutil.user32.ShowWindow(hwnd, 5)     # SW_SHOW
        winutil.user32.SetForegroundWindow(hwnd)

    def request_exit(self) -> None:
        self._exiting = True

        def close():
            try:
                self.window.destroy()
            except Exception as e:
                log.error('destroy failed: %s', type(e).__name__)
        threading.Thread(target=close, name='atlasmusic-exit', daemon=True).start()

    def visibility_watch(self) -> None:
        """A8 lifecycle: tell the backend when the window is minimized/hidden or visible again."""
        while not self._shutdown_done and not self.wctrl.closing:
            hwnd = self.wctrl.hwnd
            if hwnd:
                vis = bool(winutil.user32.IsWindowVisible(hwnd)) and not winutil.user32.IsIconic(hwnd)
                if vis != self._visible:
                    self._visible = vis
                    log.info('window %s', 'visible' if vis else 'minimized/hidden')
                    threading.Thread(target=self._call_service, args=('set_visible', vis), daemon=True).start()
            time.sleep(0.5)

    def _settings_save_failed(self) -> None:
        # SEC-14: debounced saves can't fail the command that caused them; tell the UI once.
        self.hub.emit('app.error', {'code': 'SETTINGS_SAVE_FAILED',
                                    'message': 'Settings could not be saved; changes last until Atlas Music closes.',
                                    'recoverable': True})

    @staticmethod
    def _stop_service(svc) -> None:
        try:
            svc.stop()
        except Exception as e:
            log.error('service.stop failed: %s', type(e).__name__)

    def _fatal(self, kind: str) -> None:
        if self._fatal_shown:
            return
        self._fatal_shown = True
        if kind == 'webview2_init':
            if not self.selftest:
                winutil.message_box(MSG_WEBVIEW2_INIT)
            try:
                self.window.destroy()
            except Exception:
                pass

    def _ready_watchdog(self) -> None:
        deadline = time.monotonic() + READY_WATCHDOG_S
        while time.monotonic() < deadline:
            if self.hub.ready or self._shutdown_done or self._fatal_shown:
                return
            time.sleep(0.25)
        if self.hub.ready or self._shutdown_done or self._fatal_shown:
            return
        log.error('ready signal not received within %.0f s (content loads: %d)',
                  READY_WATCHDOG_S, self.wctrl.content_loads)
        if not self.selftest:
            winutil.message_box(MSG_NOT_READY + str(self.paths.log_file), warning=True)

    # ---- window --------------------------------------------------------------------------------
    def create_window(self, webview) -> None:
        mode = self.settings.get('mode')
        w, h = MINI_SIZE if mode == 'mini' else FULL_SIZE
        on_top = mode == 'mini' or bool(self.settings.get('always_on_top'))
        self.window = webview.create_window(
            WINDOW_TITLE, url=str(FRONTEND_INDEX), js_api=None, width=w, height=h,
            min_size=MIN_SIZE, frameless=True, easy_drag=False, background_color=BACKGROUND,
            text_select=False, zoomable=False, on_top=on_top, shadow=True)
        # Exactly one function, looked up by exact name (see bridge.py docstring).
        self.window.expose(self.bridge.js_function())
        # SEC-06/07: allowlist in front of pywebview's message dispatcher + bounded command pool.
        self.window._atlasmusic_closing = lambda: self.wctrl.closing or self._shutdown_done
        self.teardown_filter = TeardownRaceFilter(self.window._atlasmusic_closing)
        logging.getLogger('pywebview').addFilter(self.teardown_filter)
        self.pool = install_all(self.window, self.bridge.handle, self.bridge.overload_response,
                                lambda: self.bridge.handle(None))
        self.wctrl.attach(self.window)
        self.hub.set_evaluator(self._guarded_eval)
        self.wctrl.on_closing = self._on_window_closing


def configure_webview(webview, debug: bool) -> None:
    s = webview.settings
    s['ALLOW_DOWNLOADS'] = False
    s['ALLOW_FILE_URLS'] = False
    s['OPEN_EXTERNAL_LINKS_IN_BROWSER'] = False   # else pywebview hands page URLs to webbrowser.open
    s['OPEN_DEVTOOLS_IN_DEBUG'] = bool(debug)
    s['REMOTE_DEBUGGING_PORT'] = None
    s['IGNORE_SSL_ERRORS'] = False
    s['SHOW_DEFAULT_MENUS'] = False


def main(argv: list[str] | None = None) -> int:
    _guard_std_streams()
    debug = _env_flag('ATLASMUSIC_DEBUG')
    selftest = _env_flag('ATLASMUSIC_SELFTEST')
    fake = _env_flag('ATLASMUSIC_FAKE_SERVICE') or selftest and not _env_flag('ATLASMUSIC_SELFTEST_REAL')

    if selftest and not os.environ.get('ATLASMUSIC_DATA_DIR'):
        import tempfile
        os.environ['ATLASMUSIC_DATA_DIR'] = tempfile.mkdtemp(prefix='atlasmusic-selftest-')

    # Before logging: a second instance must not write to (or rotate) the running instance's log.
    instance = winutil.SingleInstance(mutex_name(selftest))
    if not instance.acquired:
        # SEC-09: only a real Atlas Music window counts; the first instance may still be starting.
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            if winutil.bring_to_front(WINDOW_TITLE):
                return 0
            time.sleep(0.25)
        try:
            p = resolve_paths()
            p.ensure()
            setup_logging(p.log_file, debug)
            log.warning('single-instance lock held but no Atlas Music window found; not starting')
        except Exception:
            pass
        winutil.message_box(MSG_BLOCKED, warning=True)
        return 6

    paths = resolve_paths()
    try:
        paths.ensure()
    except OSError:
        winutil.message_box('Atlas Music cannot create its data folder:\n' + str(paths.local_dir))
        return 2
    setup_logging(paths.log_file, debug)
    log.info('Atlas Music %s starting (python %s, debug=%s, selftest=%s, fake=%s)',
             app_version(), sys.version.split()[0], debug, selftest, fake)

    try:
        if not FRONTEND_INDEX.is_file():
            log.error('frontend missing at %s', FRONTEND_INDEX)
            winutil.message_box(MSG_FRONTEND_MISSING)
            return 2
        wv2 = winutil.webview2_version()
        log.info('WebView2 runtime: %s', wv2)
        if not wv2 or not winutil.version_at_least(wv2, MIN_WEBVIEW2):
            winutil.message_box(MSG_NO_WEBVIEW2)
            return 3
        try:
            import webview
        except Exception as e:
            log.exception('pywebview import failed')
            winutil.message_box(f'Atlas Music could not load its window library ({type(e).__name__}).')
            return 4

        configure_webview(webview, debug)
        app = App(debug=debug, selftest=selftest, fake=fake)
        app.settings.load()
        app.offsets.load()
        app.start_service()
        try:
            app.create_window(webview)
        except HardeningError as e:
            log.error('hardening hook missing: %s', e)
            if not _env_flag('ATLASMUSIC_ALLOW_UNPATCHED'):
                winutil.message_box('Atlas Music cannot start safely with this version of its window '
                                    'library (pywebview). Reinstall the pinned requirements.')
                app.shutdown()
                return 7
        threading.Thread(target=app._ready_watchdog, name='atlasmusic-watchdog', daemon=True).start()
        app.reconcile_startup()
        app.start_tray()
        threading.Thread(target=app.visibility_watch, name='atlasmusic-visibility', daemon=True).start()
        if app.settings.get('check_updates') and not selftest and not _env_flag('ATLASMUSIC_NO_UPDATE_CHECK'):
            t = threading.Timer(3.0, app.updater.check)
            t.daemon = True
            t.start()

        func, args = None, None
        if selftest:
            from .selftest import SelfTest
            st = SelfTest(app)
            func, args = st.run, ()
        try:
            webview.start(func=func, args=args, gui='edgechromium', http_server=True, debug=debug,
                          private_mode=True, server=make_server_class())   # SEC-08
        except Exception as e:
            log.exception('window failed')
            winutil.message_box(f'Atlas Music window failed to start ({type(e).__name__}).\n\n'
                                f'Log: {paths.log_file}')
            app.shutdown()
            return 5
        app.shutdown()
        if selftest:
            st.post_shutdown()
            return st.exit_code()
        return 0
    finally:
        instance.release()
        log.info('exit')
        logging.shutdown()
