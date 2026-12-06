"""Windows GSMTC wrapper: session selection, snapshots, thumbnails, media commands.

All WinRT calls happen on the service's asyncio loop thread. `SessionSelector` and `artwork_data_uri`
are pure and unit-tested; `GsmtcMedia` is the thin WinRT adapter (replaced by fakes in tests).

Session priority (DESIGN_NOTES): 1. a playing session -- if several, the one that most recently *started*
playing, never flipping between two playing sessions more than once per 3 s; 2. the Windows "current
session" if it is paused; 3. the most recently active paused session; 4. none.
"""

from __future__ import annotations

import base64
import datetime as _dt
import logging
from dataclasses import dataclass

from .models import CHANGING, PAUSED, PLAYING, STOPPED, UNKNOWN, SessionSnapshot
from .normalize import sanitize_text

log = logging.getLogger("atlasmusic.backend.gsmtc")

MAX_ARTWORK_BYTES = int(1.5 * 1024 * 1024)
FLIP_GUARD_MS = 3000
TICKS_PER_MS = 10_000  # WinRT TimeSpan / seek position: 100-ns ticks

# GlobalSystemMediaTransportControlsSessionPlaybackStatus
_STATUS = {0: STOPPED, 1: STOPPED, 2: CHANGING, 3: STOPPED, 4: PLAYING, 5: PAUSED}


def map_status(v) -> str:
    try:
        return _STATUS.get(int(v), UNKNOWN)
    except (TypeError, ValueError):
        return UNKNOWN


def artwork_data_uri(data: bytes | None) -> str | None:
    """JPEG/PNG bytes (<= 1.5 MB, magic bytes checked) -> data URI, else None."""
    if not data or len(data) > MAX_ARTWORK_BYTES:
        return None
    if data[:3] == b"\xff\xd8\xff":
        mime = "image/jpeg"
    elif data[:8] == b"\x89PNG\r\n\x1a\n":
        mime = "image/png"
    else:
        return None
    return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")


# ------------------------------------------------------------------ session selection (pure)

@dataclass
class _Seen:
    status: str
    started_playing_ms: int = 0
    last_active_ms: int = 0


class SessionSelector:
    def __init__(self, flip_guard_ms: int = FLIP_GUARD_MS):
        self._guard = flip_guard_ms
        self._seen: dict[str, _Seen] = {}
        self.selected: str | None = None
        self._last_switch_ms: int | None = None

    def choose(self, sessions: list[tuple[str, str]], current_key: str | None, now_ms: int) -> str | None:
        """sessions = [(key, status)]; returns the chosen key or None."""
        keys = {k for k, _ in sessions}
        for k in list(self._seen):
            if k not in keys:
                del self._seen[k]
        for k, st in sessions:
            seen = self._seen.get(k)
            if seen is None:
                seen = self._seen[k] = _Seen(st, now_ms if st == PLAYING else 0, now_ms if st == PLAYING else 0)
            elif st == PLAYING and seen.status != PLAYING:
                seen.started_playing_ms = now_ms
            if st == PLAYING or (seen.status == PLAYING and st != PLAYING):
                seen.last_active_ms = now_ms
            seen.status = st

        status = dict(sessions)
        playing = [k for k, st in sessions if st == PLAYING]
        choice: str | None = None
        if playing:
            best = max(playing, key=lambda k: (self._seen[k].started_playing_ms, k == current_key))
            if (self.selected in playing and best != self.selected and self._last_switch_ms is not None
                    and now_ms - self._last_switch_ms < self._guard):
                best = self.selected
            choice = best
        elif current_key in status and status[current_key] == PAUSED:
            choice = current_key
        else:
            paused = [k for k, st in sessions if st == PAUSED]
            if paused:
                choice = max(paused, key=lambda k: self._seen[k].last_active_ms)
            elif current_key in status and status[current_key] == CHANGING:
                choice = current_key
        if choice != self.selected:
            self.selected = choice
            self._last_switch_ms = now_ms
        return choice


# ------------------------------------------------------------------ WinRT adapter

def _ms(td) -> int:
    if td is None:
        return 0
    if isinstance(td, _dt.timedelta):
        return int(td.total_seconds() * 1000)
    try:
        return int(td) // TICKS_PER_MS  # raw ticks
    except (TypeError, ValueError):
        return 0


def _unix_ms(dt) -> int | None:
    if not isinstance(dt, _dt.datetime):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_dt.timezone.utc)
    ms = int(dt.timestamp() * 1000)
    return ms if ms > 946684800000 else None  # before 2000 = unset (WinRT epoch default)


def _s(v, cap: int = 300) -> str:
    """GSMTC strings are untrusted (any app / web page): see normalize.sanitize_text (SEC-04)."""
    return sanitize_text(v, cap)


class GsmtcMedia:
    """Thin async adapter over GlobalSystemMediaTransportControlsSessionManager."""

    def __init__(self) -> None:
        self._mgr = None
        self._selector = SessionSelector()
        self._session = None  # selected WinRT session object

    async def init(self) -> None:
        from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as M

        self._mgr = await M.request_async()

    async def poll(self, now_ms: int) -> SessionSnapshot | None:
        if self._mgr is None:
            await self.init()
        mgr = self._mgr
        raw = list(mgr.get_sessions() or [])
        entries = []
        counts: dict[str, int] = {}
        objs = {}
        for s in raw:
            try:
                aumid = _s(s.source_app_user_model_id) or "unknown"
                n = counts.get(aumid, 0)
                counts[aumid] = n + 1
                key = aumid if n == 0 else f"{aumid}#{n}"
                st = map_status(s.get_playback_info().playback_status)
            except OSError:
                continue
            entries.append((key, st))
            objs[key] = s
        cur = None
        try:
            c = mgr.get_current_session()
            if c is not None:
                caumid = _s(c.source_app_user_model_id)
                cur = next((k for k, o in objs.items() if _s(o.source_app_user_model_id) == caumid), None)
        except OSError:
            cur = None
        key = self._selector.choose(entries, cur, now_ms)
        if key is None:
            self._session = None
            return None
        sess = objs[key]
        self._session = sess
        try:
            props = await sess.try_get_media_properties_async()
            tl = sess.get_timeline_properties()
            pb = sess.get_playback_info()
        except OSError as e:
            log.debug("session read failed: %s", e)
            return None
        start = _ms(tl.start_time)
        end = _ms(tl.end_time)
        duration = end - start if end - start > 0 else None
        ctl = pb.controls
        try:
            rate = float(pb.playback_rate) if pb.playback_rate is not None else None
        except (TypeError, ValueError):
            rate = None
        return SessionSnapshot(
            session_key=key,
            source_app=_s(sess.source_app_user_model_id, 128),
            title=_s(props.title if props else ""),
            artist=_s(props.artist if props else ""),
            album=_s(props.album_title if props else ""),
            duration_ms=duration,
            position_ms=max(0, _ms(tl.position) - start),
            updated_unix_ms=_unix_ms(tl.last_updated_time),
            status=map_status(pb.playback_status),
            rate=rate,
            can_play_pause=bool(ctl.is_play_pause_toggle_enabled or ctl.is_play_enabled or ctl.is_pause_enabled),
            can_next=bool(ctl.is_next_enabled),
            can_previous=bool(ctl.is_previous_enabled),
            can_seek=bool(ctl.is_playback_position_enabled) and duration is not None,
            thumbnail_ref=props.thumbnail if props else None,
        )

    async def read_thumbnail(self, ref) -> bytes | None:
        if ref is None:
            return None
        from winrt.windows.storage.streams import Buffer, InputStreamOptions

        stream = await ref.open_read_async()
        try:
            size = int(stream.size)
            if size <= 0 or size > MAX_ARTWORK_BYTES:
                return None
            buf = Buffer(size)
            res = await stream.read_async(buf, size, InputStreamOptions.READ_AHEAD)
            data = bytes(memoryview(res))
            return data[:MAX_ARTWORK_BYTES + 1]
        finally:
            try:
                stream.close()
            except Exception:
                pass

    async def command(self, action: str, position_ms: int | None = None) -> bool:
        s = self._session
        if s is None:
            raise LookupError("no session")
        if action == "toggle_play_pause":
            return bool(await s.try_toggle_play_pause_async())
        if action == "next":
            return bool(await s.try_skip_next_async())
        if action == "previous":
            return bool(await s.try_skip_previous_async())
        if action == "seek":
            start = _ms(s.get_timeline_properties().start_time)
            return bool(await s.try_change_playback_position_async(int(position_ms + start) * TICKS_PER_MS))
        raise ValueError(action)
