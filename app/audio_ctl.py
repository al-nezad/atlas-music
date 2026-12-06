"""Starts/stops backend.audio.AudioPulse around fullscreen (PROTOCOL v1.1 §C/§D).

The backend module is imported lazily. If it is missing or fails to construct/start, one
`app.error` AUDIO_UNAVAILABLE is emitted per session and the app carries on (the renderer falls back
to a steady glow). Never raises into the caller.

Gate (SEC-16 / SEC-19), evaluated on entering/leaving fullscreen and every 0.75 s while fullscreen:
* capture may only *start* while fullscreen AND the Atlas Music window is visible, not minimised,
  the session is unlocked AND the window is the foreground window (a page that switches to
  fullscreen while the app is in the background cannot start capture on its own; the user has to
  be looking at it);
* running capture is *paused* when the window is minimised/hidden or the session is locked, and
  resumes (subject to the start rule) when it is visible again. Losing focus alone (e.g. a second
  monitor) does not pause it.
Residual risk: while the user has the fullscreen window in front, page JS (e.g. after an XSS) gets
the four aggregate scalars; it has no network egress (CSP connect-src 'self', navigation lock).
Display-off without a lock is not detected. Start/stop are logged with the reason only.
"""
from __future__ import annotations

import logging
import threading
from typing import Any, Callable

log = logging.getLogger('atlasmusic.audio')

AUDIO_ERROR = {'code': 'AUDIO_UNAVAILABLE', 'message': 'Beat glow unavailable (could not capture audio output).',
               'recoverable': True}


def _default_factory(emit):
    from backend.audio import AudioPulse   # lazy: owned by the backend agent
    return AudioPulse(emit)


def decide(state: dict, running: bool) -> tuple[bool, str]:
    """Pure gate policy -> (should_run, reason)."""
    if not state.get('fullscreen'):
        return False, 'not fullscreen'
    if state.get('battery'):
        return False, 'battery power profile'       # A8: beat border off on battery
    if state.get('locked'):
        return False, 'session locked'
    if state.get('iconic') or not state.get('visible'):
        return False, 'window hidden or minimized'
    if running:
        return True, 'visible'
    if not state.get('foreground'):
        return False, 'window not in foreground'
    return True, 'fullscreen, visible, foreground'


class AudioController:
    def __init__(self, emit: Callable[[str, Any], None], factory: Callable | None = None):
        self._emit = emit
        self._factory = factory or _default_factory
        self._lock = threading.Lock()
        self._pulse = None
        self._error_sent = False
        self.starts = 0
        self.stops = 0

    @property
    def running(self) -> bool:
        return self._pulse is not None

    def _fail(self, what: str, e: BaseException) -> None:
        log.warning('audio pulse %s failed: %s', what, type(e).__name__)
        if not self._error_sent:
            self._error_sent = True
            self._emit('app.error', dict(AUDIO_ERROR))

    def apply(self, state: dict) -> bool:
        want, reason = decide(state, self.running)
        if want and not self.running:
            self.start(reason)
        elif not want and self.running:
            self.stop(reason)
        return want

    def start(self, reason: str = '') -> None:
        with self._lock:
            if self._pulse is not None:
                return
            try:
                p = self._factory(self._emit)
                p.start()
            except Exception as e:
                self._fail('start', e)
                return
            self._pulse = p
            self.starts += 1
        log.info('audio capture started (%s)', reason or 'requested')

    def stop(self, reason: str = '') -> None:
        with self._lock:
            p, self._pulse = self._pulse, None
        if p is None:
            return
        log.info('audio capture stopped (%s)', reason or 'requested')
        try:
            p.stop()
        except Exception as e:
            log.warning('audio pulse stop failed: %s', type(e).__name__)
        self.stops += 1
