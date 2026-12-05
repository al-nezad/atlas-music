"""Per-track manual offset memory.

A manual offset only makes sense for one recording (a music video with a 26 s intro needs +26000 ms; the
next song needs 0). Identity = LRCLIB id + media duration bucket (2 s), i.e. the same lyrics on the same
upload. Stored in `%APPDATA%\\StarLyrics\\track_offsets.json` (next to settings.json): {key: offset_ms},
LRU-bounded to MAX_ENTRIES, atomic writes, corrupt file -> empty (kept as .bad).

Flow (driven by App from the event stream):
* `track.changed` with a new track_id -> offset 0 (no key known yet);
* `lyrics.loaded` for the current track with match.lrclib_id -> key known -> saved value (or 0);
* user changes `offset_ms` (settings.update) -> remembered under the current key (0 deletes it).
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
import threading
from collections import OrderedDict
from pathlib import Path

log = logging.getLogger('starlyrics.offsets')

MAX_ENTRIES = 2000
BUCKET_MS = 2000
MAX_FILE_BYTES = 512 * 1024


def track_key(lrclib_id, duration_ms) -> str | None:
    if isinstance(lrclib_id, bool) or not isinstance(lrclib_id, int) or lrclib_id <= 0:
        return None
    if isinstance(duration_ms, (int, float)) and not isinstance(duration_ms, bool) and duration_ms > 0:
        bucket = str(int(round(duration_ms / BUCKET_MS)))
    else:
        bucket = 'na'
    return f'lrclib:{lrclib_id}:d{bucket}'


class TrackOffsets:
    def __init__(self, path: Path, limit: tuple[int, int] = (-60000, 60000)):
        self.path = Path(path)
        self.lo, self.hi = limit
        self._lock = threading.Lock()
        self._data: OrderedDict[str, int] = OrderedDict()

    def load(self) -> None:
        with self._lock:
            self._data.clear()
            try:
                if not self.path.exists():
                    return
                if self.path.stat().st_size > MAX_FILE_BYTES:
                    raise ValueError('too large')
                raw = json.loads(self.path.read_text(encoding='utf-8'))
                if not isinstance(raw, dict):
                    raise ValueError('not an object')
            except Exception as e:
                log.warning('track offsets unreadable (%s); starting empty', type(e).__name__)
                try:
                    shutil.copyfile(self.path, self.path.with_name(self.path.name + '.bad'))
                except OSError:
                    pass
                return
            for k, v in list(raw.items())[-MAX_ENTRIES:]:
                if isinstance(k, str) and k.startswith('lrclib:') and len(k) < 64 and isinstance(v, int) \
                        and not isinstance(v, bool) and self.lo <= v <= self.hi and v != 0:
                    self._data[k] = v

    def get(self, key: str | None) -> int:
        if not key:
            return 0
        with self._lock:
            return self._data.get(key, 0)

    def set(self, key: str | None, value: int) -> bool:
        if not key or isinstance(value, bool) or not isinstance(value, int) or not self.lo <= value <= self.hi:
            return False
        with self._lock:
            if value == 0:
                if self._data.pop(key, None) is None:
                    return True
            else:
                self._data[key] = value
                self._data.move_to_end(key)
                while len(self._data) > MAX_ENTRIES:
                    self._data.popitem(last=False)
            data = json.dumps(self._data)
        return self._save(data)

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)

    def _save(self, data: str) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix='.offsets-', suffix='.tmp', dir=str(self.path.parent))
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as f:
                    f.write(data)
                os.replace(tmp, self.path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            return True
        except Exception as e:
            log.error('track offsets save failed: %s', type(e).__name__)
            return False


class OffsetTracker:
    """Follows the event stream and applies/remembers per-track offsets. Thread-safe."""

    def __init__(self, store: TrackOffsets, apply_offset):
        self.store = store
        self._apply = apply_offset          # apply_offset(int): set settings.offset_ms + emit settings.changed
        self._lock = threading.Lock()
        self._track_id = None
        self._duration = None
        self.key: str | None = None

    def on_event(self, name: str, payload) -> None:
        if name == 'track.changed':
            tid = payload.get('track_id') if isinstance(payload, dict) else None
            with self._lock:
                if tid == self._track_id:
                    self._duration = payload.get('duration_ms') if isinstance(payload, dict) else None
                    return
                self._track_id = tid
                self._duration = payload.get('duration_ms') if isinstance(payload, dict) else None
                self.key = None
            self._apply(0)
        elif name == 'lyrics.loaded' and isinstance(payload, dict):
            match = payload.get('match') if isinstance(payload.get('match'), dict) else {}
            with self._lock:
                if payload.get('track_id') != self._track_id:
                    return
                key = track_key(match.get('lrclib_id'), self._duration)
                if key == self.key:
                    return
                self.key = key
            if key:
                self._apply(self.store.get(key))

    def on_user_offset(self, value: int) -> None:
        with self._lock:
            key = self.key
        if key:
            self.store.set(key, value)
