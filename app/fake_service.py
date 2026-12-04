"""Fake LyricsService for self-test / dev (STARLYRICS_FAKE_SERVICE=1). Same interface as
backend.service.LyricsService (contracts/PROTOCOL.md). Replays contracts/fixtures."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Callable

from .paths import REPO_ROOT

FIXTURES = REPO_ROOT / 'contracts' / 'fixtures'


def _load(name: str) -> dict | None:
    try:
        return json.loads((FIXTURES / name).read_text(encoding='utf-8'))
    except Exception:
        return None


class FakeLyricsService:
    def __init__(self, emit: Callable[[str, dict | None], None], cache_dir: Path):
        self._emit = emit
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.commands: list[str] = []
        self.track = _load('track.json') or {
            'track_id': 't-fake', 'title': 'Fake', 'artist': 'Fake', 'album': '', 'duration_ms': 60000,
            'source_app': 'Fake.exe', 'artwork': None}
        self.lyrics = _load('lyrics_word.json')
        self._t0 = time.time() * 1000
        self._seq = 0
        self._playing = True
        self._pos0 = 0

    # -- interface -------------------------------------------------------------------------------
    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name='fake-service', daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(2)

    def command(self, name: str, payload: dict) -> dict:
        with self._lock:
            self.commands.append(name)
        if name == 'app.get_state':
            return {'ok': True, 'error': None, 'data': {
                'track': self.track, 'lyrics': self.lyrics, 'clock': self._clock('snap'),
                'playback': self._playback(), 'app': {'status': 'ready', 'message': None}}}
        if name == 'player.toggle_play_pause':
            self._pos0 = self._position()
            self._t0 = time.time() * 1000
            self._playing = not self._playing
            self._emit('playback.state', self._playback())
            self._emit('clock.sync', self._clock('snap'))
            return {'ok': True, 'error': None, 'data': {}}
        if name in ('player.next', 'player.previous'):
            return {'ok': True, 'error': None, 'data': {}}
        if name == 'player.seek':
            return {'ok': False, 'error': 'NOT_SUPPORTED', 'data': None}
        if name == 'lyrics.retry':
            return {'ok': True, 'error': None, 'data': {}}
        return {'ok': False, 'error': 'UNKNOWN_COMMAND', 'data': None}

    # -- internals -------------------------------------------------------------------------------
    def _position(self) -> int:
        if not self._playing:
            return self._pos0
        dur = self.track.get('duration_ms') or 60000
        return int(self._pos0 + (time.time() * 1000 - self._t0)) % dur

    def _playback(self) -> dict:
        return {'track_id': self.track['track_id'], 'status': 'playing' if self._playing else 'paused',
                'can_play_pause': True, 'can_next': True, 'can_previous': True, 'can_seek': False}

    def _clock(self, kind: str) -> dict:
        self._seq += 1
        return {'track_id': self.track['track_id'], 'position_ms': self._position(),
                'anchor_unix_ms': int(time.time() * 1000), 'rate': 1.0,
                'status': 'playing' if self._playing else 'paused', 'seq': self._seq, 'kind': kind}

    def _run(self) -> None:
        self._emit('app.state', {'status': 'ready', 'message': None})
        self._emit('track.changed', self.track)
        self._emit('playback.state', self._playback())
        self._emit('clock.sync', self._clock('snap'))
        if self.lyrics:
            self._emit('lyrics.loaded', self.lyrics)
        while not self._stop.wait(0.5):
            self._emit('clock.sync', self._clock('slew'))
