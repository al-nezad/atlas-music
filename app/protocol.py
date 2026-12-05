"""Envelope + command validation for the JS -> Python bridge (contracts/PROTOCOL.md v1.0).

Everything coming from JS is untrusted. Validation is strict: exact envelope keys, exact payload keys,
type and range checks. Nothing here raises for bad input; failures become error codes.
"""
from __future__ import annotations

import json
import time
from typing import Any

from .settings import OFFSET_MAX, OFFSET_MIN

PROTOCOL = '1.0'
MAX_MESSAGE_BYTES = 64 * 1024
MAX_NAME_LEN = 64
MAX_REQUEST_ID_LEN = 64
MAX_TRACK_ID_LEN = 256
MAX_SEEK_MS = 24 * 3600 * 1000

ERROR_CODES = frozenset({
    'INVALID_ARGUMENT', 'UNKNOWN_COMMAND', 'SESSION_NOT_FOUND', 'NOT_SUPPORTED',
    'WINDOW_OPERATION_FAILED', 'INTERNAL_ERROR',
})

ENVELOPE_KEYS = frozenset({'protocol', 'type', 'name', 'request_id', 'timestamp', 'payload'})
ENVELOPE_REQUIRED = frozenset({'protocol', 'type', 'name', 'request_id', 'payload'})

# Snapshot keys returned by app.get_state, keyed by the event that feeds them.
EVENT_TO_STATE_KEY = {
    'track.changed': 'track',
    'lyrics.loaded': 'lyrics',
    'clock.sync': 'clock',
    'playback.state': 'playback',
    'app.state': 'app',
    'settings.changed': 'settings',
    'sync.auto': 'sync',            # PROTOCOL A5
    'autosync.pack': 'pack',        # PROTOCOL A8
    'app.update': 'update',         # PROTOCOL A8 (store.js)
}
KNOWN_EVENTS = frozenset(EVENT_TO_STATE_KEY) | {'app.error', 'audio.pulse'}
LOSSY_EVENTS = frozenset({'audio.pulse'})   # latest-only slot, never queued, never in snapshots


class Invalid(Exception):
    """Payload failed validation (-> INVALID_ARGUMENT)."""


def now_ms() -> int:
    return int(time.time() * 1000)


def envelope(type_: str, name: str, payload: Any, request_id: str | None = None) -> dict:
    return {'protocol': PROTOCOL, 'type': type_, 'name': name, 'request_id': request_id,
            'timestamp': now_ms(), 'payload': payload}


def result(ok: bool, error: str | None = None, data: Any = None) -> dict:
    if not ok and error not in ERROR_CODES:
        error = 'INTERNAL_ERROR'
    return {'ok': bool(ok), 'error': None if ok else error, 'data': data if ok else None}


def ok(data: Any = None) -> dict:
    return result(True, None, data if data is not None else {})


def err(code: str) -> dict:
    return result(False, code, None)


def dumps(obj: Any) -> str:
    """The only serializer used toward JS: ASCII-only, no NaN."""
    return json.dumps(obj, ensure_ascii=True, allow_nan=False, separators=(',', ':'))


def _reject_constant(name: str):
    raise ValueError('non-finite number')


def parse_envelope(message_json: Any) -> tuple[dict | None, str | None, str | None, str | None]:
    """Returns (envelope, name, request_id, error_code). On error, name/request_id are echoed only
    if they individually validated."""
    if not isinstance(message_json, str):
        return None, None, None, 'INVALID_ARGUMENT'
    if len(message_json) > MAX_MESSAGE_BYTES or len(message_json.encode('utf-8', 'surrogatepass')) > MAX_MESSAGE_BYTES:
        return None, None, None, 'INVALID_ARGUMENT'
    try:
        msg = json.loads(message_json, parse_constant=_reject_constant)
    except (ValueError, RecursionError, TypeError):
        return None, None, None, 'INVALID_ARGUMENT'
    if not isinstance(msg, dict):
        return None, None, None, 'INVALID_ARGUMENT'

    name = msg.get('name')
    name = name if isinstance(name, str) and 0 < len(name) <= MAX_NAME_LEN else None
    rid = msg.get('request_id')
    rid = rid if isinstance(rid, str) and 0 < len(rid) <= MAX_REQUEST_ID_LEN else None

    keys = set(msg)
    if not ENVELOPE_REQUIRED <= keys or not keys <= ENVELOPE_KEYS:
        return None, name, rid, 'INVALID_ARGUMENT'
    if msg['protocol'] != PROTOCOL or msg['type'] != 'command':
        return None, name, rid, 'INVALID_ARGUMENT'
    if name is None or rid is None:
        return None, name, rid, 'INVALID_ARGUMENT'
    ts = msg.get('timestamp')
    if ts is not None and (isinstance(ts, bool) or not isinstance(ts, (int, float))):
        return None, name, rid, 'INVALID_ARGUMENT'
    if not isinstance(msg['payload'], dict):
        return None, name, rid, 'INVALID_ARGUMENT'
    return msg, name, rid, None


# ---- payload validators: return a cleaned payload dict or raise Invalid -------------------------

def _exact_keys(p: dict, keys: set[str]) -> None:
    if set(p) != keys:
        raise Invalid()


def _int(v: Any, lo: int, hi: int) -> int:
    # Strict per contract: JSON integers only (JS JSON.stringify(1234) -> 1234; 1234.5 is rejected).
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise Invalid()
    return v


def _empty(p: dict) -> dict:
    _exact_keys(p, set())
    return {}


def _seek(p: dict) -> dict:
    _exact_keys(p, {'position_ms'})
    return {'position_ms': _int(p['position_ms'], 0, MAX_SEEK_MS)}


def _retry(p: dict) -> dict:
    _exact_keys(p, {'track_id'})
    t = p['track_id']
    if not isinstance(t, str) or not 0 < len(t) <= MAX_TRACK_ID_LEN:
        raise Invalid()
    return {'track_id': t}


def _settings_update(p: dict) -> dict:
    _exact_keys(p, {'key', 'value'})
    key, value = p['key'], p['value']
    if key == 'offset_ms':
        return {'key': key, 'value': _int(value, OFFSET_MIN, OFFSET_MAX)}
    if key in ('always_on_top', 'auto_sync', 'start_with_windows', 'check_updates'):
        if not isinstance(value, bool):
            raise Invalid()
        return {'key': key, 'value': value}
    if key == 'power_profile':
        if not isinstance(value, str) or value not in ('performance', 'balanced', 'battery'):
            raise Invalid()
        return {'key': key, 'value': value}
    raise Invalid()  # 'mode' goes through window.set_mode only


def _set_mode(p: dict) -> dict:
    _exact_keys(p, {'mode'})
    if not isinstance(p['mode'], str) or p['mode'] not in ('full', 'mini', 'fullscreen'):
        raise Invalid()
    return {'mode': p['mode']}


VALIDATORS = {
    'app.get_state': _empty,
    'player.toggle_play_pause': _empty,
    'player.next': _empty,
    'player.previous': _empty,
    'player.seek': _seek,
    'lyrics.retry': _retry,
    'settings.update': _settings_update,
    'window.set_mode': _set_mode,
    'window.minimize': _empty,
    'autosync.pack_install': _empty,   # A8, handled by the lyrics service
    'autosync.pack_cancel': _empty,
    'autosync.pack_remove': _empty,
    'window.close': _empty,
    'app.open_release_page': _empty,   # A8: opens only the URL our own update check found
}
BACKEND_COMMANDS = frozenset({'player.toggle_play_pause', 'player.next', 'player.previous',
                              'player.seek', 'lyrics.retry',
                              'autosync.pack_install', 'autosync.pack_cancel', 'autosync.pack_remove'})


def normalize_backend_result(res: Any) -> dict:
    """Never trust the shape of what a service returns."""
    if not isinstance(res, dict) or not isinstance(res.get('ok'), bool):
        return err('INTERNAL_ERROR')
    if res['ok']:
        data = res.get('data')
        return ok(data if isinstance(data, dict) else {})
    code = res.get('error')
    return err(code if code in ERROR_CODES else 'INTERNAL_ERROR')
