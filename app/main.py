"""StarLyrics entry point (run.py -> app.main.main()).

Environment:
  STARLYRICS_DEBUG=1         pywebview debug: devtools, context menu, accelerator keys, verbose log
  STARLYRICS_SELFTEST=1      run automated checks against the real window, then exit (see selftest.py)
  STARLYRICS_FAKE_SERVICE=1  use the fixture-replaying fake service instead of backend.service
  STARLYRICS_DATA_DIR=<dir>  redirect settings/cache/log (tests, self-test)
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
from .paths import FRONTEND_INDEX, resolve_paths
from .settings import SettingsStore
from .window import BACKGROUND, FULL_SIZE, MIN_SIZE, MINI_SIZE, WindowController

log = logging.getLogger('starlyrics')

MUTEX_NAME = 'Local\\StarLyrics.SingleInstance.v1'
MIN_WEBVIEW2 = '86.0.622.0'
READY_WATCHDOG_S = 30.0

MSG_NO_WEBVIEW2 = (
    'StarLyrics needs the Microsoft Edge WebView2 Runtime, which was not found on this PC.\n\n'
    'Install it from Microsoft ("Evergreen WebView2 Runtime"), then start StarLyrics again.')
MSG_WEBVIEW2_INIT = (
    'StarLyrics could not start its display (WebView2 failed to initialize).\n\n'
    'Try restarting the PC or repairing "Microsoft Edge WebView2 Runtime" in Apps & features.')
MSG_NOT_READY = (
    'StarLyrics started but its display did not finish loading.\n\n'
    'Details were written to the log file:\n')
MSG_BLOCKED = (
    'StarLyrics is already running or blocked.\n\n'
    "Another program holds StarLyrics' single-instance lock, but no StarLyrics window was found. "
    'Close other copies (Task Manager) or sign out and back in, then try again.')
MSG_FRONTEND_MISSING = 'StarLyrics is incomplete: the frontend files are missing.\n\nReinstall the app.'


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
        self.wctrl.on_audio_state = self.audio.apply      # SEC-16/19 gate
        self.autosync = AutoSyncSwitch(lambda: self.service, lambda: self.settings.get('auto_sync'),
                                       winutil.session_locked)
        self.bridge.on_setting_changed = lambda k, v: self.autosync.refresh() if k == 'auto_sync' else None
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
        threading.Thread(target=stop_capture, name='starlyrics-closing', daemon=True).start()

    def _settings_save_failed(self) -> None:
        # SEC-14: debounced saves can't fail the command that caused them; tell the UI once.
        self.hub.emit('app.error', {'code': 'SETTINGS_SAVE_FAILED',
                                    'message': 'Settings could not be saved; changes last until StarLyrics closes.',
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
        self.window._starlyrics_closing = lambda: self.wctrl.closing or self._shutdown_done
        self.teardown_filter = TeardownRaceFilter(self.window._starlyrics_closing)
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
    debug = _env_flag('STARLYRICS_DEBUG')
    selftest = _env_flag('STARLYRICS_SELFTEST')
    fake = _env_flag('STARLYRICS_FAKE_SERVICE') or selftest and not _env_flag('STARLYRICS_SELFTEST_REAL')

    if selftest and not os.environ.get('STARLYRICS_DATA_DIR'):
        import tempfile
        os.environ['STARLYRICS_DATA_DIR'] = tempfile.mkdtemp(prefix='starlyrics-selftest-')

    # Before logging: a second instance must not write to (or rotate) the running instance's log.
    instance = winutil.SingleInstance(MUTEX_NAME + ('.selftest.%d' % os.getpid() if selftest else ''))
    if not instance.acquired:
        # SEC-09: only a real StarLyrics window counts; the first instance may still be starting.
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            if winutil.bring_to_front(WINDOW_TITLE):
                return 0
            time.sleep(0.25)
        try:
            p = resolve_paths()
            p.ensure()
            setup_logging(p.log_file, debug)
            log.warning('single-instance lock held but no StarLyrics window found; not starting')
        except Exception:
            pass
        winutil.message_box(MSG_BLOCKED, warning=True)
        return 6

    paths = resolve_paths()
    try:
        paths.ensure()
    except OSError:
        winutil.message_box('StarLyrics cannot create its data folder:\n' + str(paths.local_dir))
        return 2
    setup_logging(paths.log_file, debug)
    log.info('StarLyrics %s starting (python %s, debug=%s, selftest=%s, fake=%s)',
             __version__, sys.version.split()[0], debug, selftest, fake)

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
            winutil.message_box(f'StarLyrics could not load its window library ({type(e).__name__}).')
            return 4

        configure_webview(webview, debug)
        app = App(debug=debug, selftest=selftest, fake=fake)
        app.settings.load()
        app.start_service()
        try:
            app.create_window(webview)
        except HardeningError as e:
            log.error('hardening hook missing: %s', e)
            if not _env_flag('STARLYRICS_ALLOW_UNPATCHED'):
                winutil.message_box('StarLyrics cannot start safely with this version of its window '
                                    'library (pywebview). Reinstall the pinned requirements.')
                app.shutdown()
                return 7
        threading.Thread(target=app._ready_watchdog, name='starlyrics-watchdog', daemon=True).start()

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
            winutil.message_box(f'StarLyrics window failed to start ({type(e).__name__}).\n\n'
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
