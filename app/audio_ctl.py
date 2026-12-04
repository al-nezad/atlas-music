"""Starts/stops backend.audio.AudioPulse around fullscreen (PROTOCOL v1.1 §C/§D).

The backend module is imported lazily. If it is missing or fails to construct/start, one
`app.error` AUDIO_UNAVAILABLE is emitted per session and the app carries on (the renderer falls back
to a steady glow). Never raises into the caller.
"""
from __future__ import annotations

import logging
import threading
from typing import Any, Callable

log = logging.getLogger('starlyrics.audio')

AUDIO_ERROR = {'code': 'AUDIO_UNAVAILABLE', 'message': 'Beat glow unavailable (could not capture audio output).',
               'recoverable': True}


def _default_factory(emit):
    from backend.audio import AudioPulse   # lazy: owned by the backend agent
    return AudioPulse(emit)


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

    def start(self) -> None:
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

    def stop(self) -> None:
        with self._lock:
            p, self._pulse = self._pulse, None
        if p is None:
            return
        try:
            p.stop()
        except Exception as e:
            log.warning('audio pulse stop failed: %s', type(e).__name__)
        self.stops += 1
