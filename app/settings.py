"""Persistent user settings (validated, atomic writes, corrupt-file recovery).

Public keys (sent to JS in `settings.changed`): offset_ms, mode, always_on_top.
Anything else in the file is ignored. Values that fail validation fall back to defaults.
"""
from __future__ import annotations

import json
import logging
import math
import os
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Any

log = logging.getLogger('starlyrics.settings')

DEFAULTS: dict[str, Any] = {'offset_ms': 0, 'mode': 'full', 'always_on_top': False, 'auto_sync': True,
                            'power_profile': 'balanced', 'start_with_windows': False, 'check_updates': True}
POWER_PROFILES = ('performance', 'balanced', 'battery')
OFFSET_MIN, OFFSET_MAX = -60000, 60000   # +-60 s: music videos with long intros (no Auto-sync pack)
MODES = ('full', 'mini')
MAX_FILE_BYTES = 64 * 1024


class SettingsError(ValueError):
    """A value failed validation."""


def coerce_int(value: Any) -> int:
    """Strict int: real ints, or finite floats (JS numbers) rounded. Never bool/str."""
    if isinstance(value, bool):
        raise SettingsError('bool is not an int')
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return int(round(value))
    raise SettingsError('not an int')


def validate_value(key: str, value: Any) -> Any:
    if key == 'offset_ms':
        v = coerce_int(value)
        if not OFFSET_MIN <= v <= OFFSET_MAX:
            raise SettingsError('offset_ms out of range')
        return v
    if key == 'mode':
        if value not in MODES or not isinstance(value, str):
            raise SettingsError('bad mode')
        return value
    if key in ('always_on_top', 'auto_sync', 'start_with_windows', 'check_updates'):
        if not isinstance(value, bool):
            raise SettingsError(f'{key} must be bool')
        return value
    if key == 'power_profile':
        if not isinstance(value, str) or value not in POWER_PROFILES:
            raise SettingsError('bad power_profile')
        return value
    raise SettingsError('unknown key')


class SettingsStore:
    """Thread-safe settings with atomic, debounced persistence.

    * update() changes memory immediately; the disk write happens `debounce` seconds after the last
      change (one write per burst, e.g. holding the offset key), and flush() writes synchronously.
    * A *runtime* mode override (only "fullscreen") is reported by snapshot()/get('mode') but never
      persisted: restart opens in the last windowed mode (PROTOCOL v1.1 §B).
    """

    def __init__(self, path: Path, debounce: float = 0.3):
        self._path = Path(path)
        self._lock = threading.RLock()
        self._values: dict[str, Any] = dict(DEFAULTS)
        self._dirty = False
        self._debounce = debounce
        self._timer: threading.Timer | None = None
        self._runtime_mode: str | None = None
        self.writes = 0   # diagnostics/tests
        self.save_failures = 0
        self.on_save_error = None   # called once per failure streak (SEC-14)
        self._error_reported = False

    @property
    def path(self) -> Path:
        return self._path

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            snap = dict(self._values)
            if self._runtime_mode:
                snap['mode'] = self._runtime_mode
            return snap

    def persisted(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._values)

    def get(self, key: str) -> Any:
        with self._lock:
            return self.snapshot()[key]

    def set_runtime_mode(self, mode: str | None) -> None:
        if mode not in (None, 'fullscreen'):
            raise SettingsError('bad runtime mode')
        with self._lock:
            self._runtime_mode = mode

    def load(self) -> dict[str, Any]:
        """Load from disk. Missing → defaults. Corrupt → defaults + keep a `.bad` copy."""
        with self._lock:
            self._values = dict(DEFAULTS)
            try:
                if not self._path.exists():
                    return self.snapshot()
                size = self._path.stat().st_size
                if size > MAX_FILE_BYTES:
                    raise ValueError('settings file too large')
                raw = self._path.read_text(encoding='utf-8')
                data = json.loads(raw)
                if not isinstance(data, dict):
                    raise ValueError('settings root is not an object')
            except Exception as e:  # corrupt / unreadable
                log.warning('settings file unreadable (%s); using defaults', type(e).__name__)
                self._quarantine()
                return self.snapshot()
            for key in DEFAULTS:
                if key in data:
                    try:
                        self._values[key] = validate_value(key, data[key])
                    except SettingsError:
                        log.warning('settings: invalid value for %s ignored', key)
            return self.snapshot()

    def _quarantine(self) -> None:
        try:
            bad = self._path.with_name(self._path.name + '.bad')
            shutil.copyfile(self._path, bad)
        except Exception:
            log.exception('could not keep .bad copy of settings')

    def update(self, key: str, value: Any) -> dict[str, Any]:
        """Validate + set + persist. Raises SettingsError. Returns full snapshot."""
        if key not in DEFAULTS:
            raise SettingsError('unknown key')
        v = validate_value(key, value)
        with self._lock:
            self._values[key] = v
            self._dirty = True
            self._schedule_locked()
            return self.snapshot()

    def _schedule_locked(self) -> None:
        if self._debounce <= 0:
            self.save()
            return
        if self._timer is not None:
            self._timer.cancel()
        self._timer = threading.Timer(self._debounce, self.flush)
        self._timer.daemon = True
        self._timer.start()

    def save(self) -> bool:
        """Atomic write (temp file in same dir + os.replace)."""
        with self._lock:
            data = json.dumps(self._values, indent=2, sort_keys=True)
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp = tempfile.mkstemp(prefix='.settings-', suffix='.tmp', dir=str(self._path.parent))
                try:
                    with os.fdopen(fd, 'w', encoding='utf-8') as f:
                        f.write(data)
                        f.flush()
                        os.fsync(f.fileno())
                    os.replace(tmp, self._path)
                except BaseException:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    raise
                self._dirty = False
                self.writes += 1
                self._error_reported = False
                return True
            except Exception as e:
                self.save_failures += 1
                log.error('settings save failed: %s', type(e).__name__)
                if not self._error_reported and self.on_save_error is not None:
                    self._error_reported = True
                    try:
                        self.on_save_error()
                    except Exception:
                        pass
                return False

    def flush(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            if self._dirty:
                self.save()
