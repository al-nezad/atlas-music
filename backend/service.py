"""LyricsService: the backend facade used by app/ (contracts/PROTOCOL.md "Python module interfaces").

Threading model
---------------
* One daemon thread runs a private asyncio loop: GSMTC polling (250 ms), clock, event emission.
* Blocking HTTP (LRCLIB) runs on a short-lived daemon thread per lookup, so an in-flight request can
  never delay `stop()` or interpreter exit; results for a track that is no longer current are dropped.
* SQLite runs on one dedicated daemon worker thread (the connection never crosses threads).
* `command()` is thread-safe: `app.get_state` reads a lock-protected snapshot; player/lyrics commands are
  marshalled onto the loop and waited for at most 3 s.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import queue
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .cache import LyricsCache
from .clock import ClockTracker, TimelineSample
from .gsmtc import GsmtcMedia, artwork_data_uri
from .lookup import lookup as default_lookup
from .lrclib import LrclibClient
from .models import (
    ERROR, LINE_SYNCED, LOADING, NOT_FOUND, WORD_SYNCED, LookupOutcome, SessionSnapshot, lyrics_payload,
)
from .normalize import build_plan, cache_key, norm

log = logging.getLogger("starlyrics.backend.service")

POLL_INTERVAL_S = 0.25
COMMAND_TIMEOUT_S = 3.0
MEDIA_CALL_TIMEOUT_S = 2.5
JOIN_TIMEOUT_S = 2.0
ARTWORK_RETRIES = 3
ARTWORK_RETRY_DELAY_S = 1.5
MAX_SEEK_MS = 24 * 3600 * 1000
DURATION_SETTLE_MS = 1500
RELOOKUP_DURATION_MS = 2000
LOOKUP_DEBOUNCE_S = 0.7
LOOKUP_TIMEOUT_S = 45.0

EVENT_KEYS = {
    "track": "track.changed",
    "lyrics": "lyrics.loaded",
    "clock": "clock.sync",
    "playback": "playback.state",
    "app": "app.state",
    "sync": "sync.auto",
    "pack": "autosync.pack",
}
_AUTO = object()  # sentinel: create the real AutoSync when the real GSMTC source is used

# error codes (PROTOCOL)
INVALID_ARGUMENT = "INVALID_ARGUMENT"
UNKNOWN_COMMAND = "UNKNOWN_COMMAND"
SESSION_NOT_FOUND = "SESSION_NOT_FOUND"
NOT_SUPPORTED = "NOT_SUPPORTED"
INTERNAL_ERROR = "INTERNAL_ERROR"


def _ok(data: dict | None = None) -> dict:
    return {"ok": True, "error": None, "data": data if data is not None else {}}


def _err(code: str) -> dict:
    return {"ok": False, "error": code, "data": None}


def _wall_ms() -> int:
    return int(time.time() * 1000)


class _DbWorker:
    """Single daemon thread owning the sqlite connection."""

    def __init__(self, cache: LyricsCache):
        self.cache = cache
        self._q: queue.Queue = queue.Queue()
        self._t = threading.Thread(target=self._run, name="starlyrics-cache", daemon=True)
        self._t.start()

    def _run(self) -> None:
        while True:
            item = self._q.get()
            if item is None:
                self.cache.close()
                return
            fn, args, done = item
            try:
                res = fn(*args)
            except Exception as e:  # never kill the worker
                log.warning("cache op failed: %s", type(e).__name__)
                res = None
            done(res)

    def call(self, loop: asyncio.AbstractEventLoop, fn, *args) -> asyncio.Future:
        fut = loop.create_future()

        def done(res):
            def _set():
                if not fut.done():
                    fut.set_result(res)
            try:
                loop.call_soon_threadsafe(_set)
            except RuntimeError:  # loop closed
                pass

        self._q.put((fn, args, done))
        return fut

    def close(self) -> None:
        self._q.put(None)


def _run_in_daemon(loop: asyncio.AbstractEventLoop, fn, *args, **kwargs) -> asyncio.Future:
    fut = loop.create_future()

    def target():
        try:
            res, exc = fn(*args, **kwargs), None
        except BaseException as e:  # delivered to the awaiting coroutine
            res, exc = None, e

        def _set():
            if fut.done():
                return
            if exc is not None:
                fut.set_exception(exc)
            else:
                fut.set_result(res)
        try:
            loop.call_soon_threadsafe(_set)
        except RuntimeError:
            pass

    threading.Thread(target=target, name="starlyrics-http", daemon=True).start()
    return fut


class LyricsService:
    def __init__(
        self,
        emit: Callable[[str, dict | None], None],
        cache_dir: Path,
        *,
        media: Any = None,
        client: LrclibClient | None = None,
        lookup_fn: Callable[..., Any] | None = None,
        now_ms: Callable[[], int] = _wall_ms,
        poll_interval: float = POLL_INTERVAL_S,
        autosync: Any = _AUTO,
        pack: Any = _AUTO,
    ):
        self._emit_cb = emit
        self._cache_dir = Path(cache_dir)
        self._media = media
        self._client = client or LrclibClient()
        self._lookup = lookup_fn or default_lookup
        self._now = now_ms
        self._interval = poll_interval

        self._lock = threading.RLock()
        self._latest: dict[str, Any] = {k: None for k in EVENT_KEYS.values()}
        self._latest["app.state"] = {"status": "starting", "message": None}
        self._started = False
        self._stopped = False
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_evt: asyncio.Event | None = None
        self._wake: asyncio.Event | None = None
        self._db: _DbWorker | None = None

        # loop-thread state
        self._clock = ClockTracker()
        self._counter = 0
        self._track: dict | None = None
        self._track_key: tuple | None = None
        self._snap: SessionSnapshot | None = None
        self._lyrics_gen = 0
        self._lyrics_status: str | None = None
        self._lookup_duration: int | None = None
        self._lyrics_task: asyncio.Task | None = None
        self._art_task: asyncio.Task | None = None
        self._none_announced = False
        self._poll_failures = 0
        self._media_ready = False
        self._error_active = False  # an app.error is showing; cleared with app.error null
        # A5 auto-sync: runs on its own thread; reads _sync_info (replaced atomically, never mutated)
        self._sync_info: dict | None = None
        if autosync is _AUTO:
            autosync = None
            if media is None:  # real GSMTC playback -> real loopback audio to measure against
                from .autosync import AutoSync
                autosync = AutoSync(self._emit, lambda: self._sync_info, store=self._store_sync,
                                    on_switch=self._switch_version, store_align=self._store_align)
        self._autosync = autosync
        # A8 Auto-sync pack (download / install / remove of the inference runtime)
        if pack is _AUTO:
            pack = None
            if media is None:
                from .runtime.pack import PackManager
                pack = PackManager(self._emit)
        self._pack = pack

    # ================================================================== public API

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
        self._thread = threading.Thread(target=self._thread_main, name="starlyrics-backend", daemon=True)
        self._thread.start()
        if self._autosync is not None:
            try:
                self._autosync.start()
            except Exception as e:
                log.warning("autosync start failed: %s", type(e).__name__)
        if self._pack is not None:  # announce absent / unsupported / ready without blocking the caller
            threading.Thread(target=self._pack_refresh, name="starlyrics-pack-state", daemon=True).start()

    def stop(self) -> None:
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
        loop, evt = self._loop, self._stop_evt
        if self._autosync is not None:
            try:
                self._autosync.signal_stop()  # stops in parallel with the loop thread
            except Exception:
                pass
        if loop is not None and evt is not None:
            try:
                loop.call_soon_threadsafe(evt.set)
            except RuntimeError:
                pass
        t0 = time.monotonic()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(JOIN_TIMEOUT_S)
            if self._thread.is_alive():
                log.warning("backend thread did not stop within %.1f s", JOIN_TIMEOUT_S)
        if self._autosync is not None:
            try:
                self._autosync.stop(timeout=max(0.05, JOIN_TIMEOUT_S - (time.monotonic() - t0)))
            except Exception:
                pass

    def _pack_refresh(self) -> None:
        try:
            self._pack.refresh()
        except Exception as e:
            log.warning("pack state check failed: %s", type(e).__name__)

    def set_auto_sync(self, enabled: bool) -> None:
        """Setting `auto_sync` (A5). False: no capture for sync, auto offset 0. Thread-safe."""
        if self._autosync is not None:
            self._autosync.set_enabled(bool(enabled))

    def _switch_version(self, track_id: str, alt: dict) -> None:
        """Called from the AutoSync thread: the global aligner found that another LRCLIB timing version of
        the same song fits the playing audio clearly better (Hard rule 0). Shows it for the same track_id."""
        loop = self._loop
        if loop is None or self._stopped:
            return
        try:
            loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self._apply_switch(track_id, alt)))
        except RuntimeError:
            pass

    async def _apply_switch(self, track_id: str, alt: dict) -> None:
        if self._track is None or self._track.get("track_id") != track_id:
            return
        status, lines, match = alt.get("status"), alt.get("lines") or [], alt.get("match")
        if status not in (WORD_SYNCED, LINE_SYNCED) or not lines:
            return
        gen = self._lyrics_gen
        self._lyrics_status = status
        log.info("lyrics version switched by audio fit: #%s", (match or {}).get("lrclib_id"))
        self._emit("lyrics.loaded", lyrics_payload(track_id, status, lines, match))
        hints = {"lrc_duration_ms": alt.get("lrc_duration_ms"), "switched": True, "alternatives": []}
        await self._arm_autosync(track_id, gen, status, lines, match, self._track.get("duration_ms"), hints)

    def _store_align(self, key: str, record: dict) -> None:
        """AutoSync thread: persist an aligner lock (A8 alignment cache) on the cache worker."""
        db = self._db
        if db is not None and not self._stopped:
            db._q.put((db.cache.put_align, (key, record), lambda _res: None))

    def set_visible(self, visible: bool) -> None:
        """A8 lifecycle: window hidden/minimized -> no new inference; the worker is terminated after the power
        profile's grace period. Thread-safe."""
        if self._autosync is not None and hasattr(self._autosync, "set_visible"):
            self._autosync.set_visible(bool(visible))

    def set_power_profile(self, profile: str) -> None:
        """A8: performance | balanced | battery (battery: inference only until the first lock). Thread-safe."""
        if self._autosync is not None and hasattr(self._autosync, "set_power_profile"):
            self._autosync.set_power_profile(str(profile))

    def _store_sync(self, key: str, record: dict) -> None:
        """Called from the AutoSync thread: persist a locked offset on the cache worker (fire and forget)."""
        db = self._db
        if db is not None and not self._stopped:
            db._q.put((db.cache.put_sync, (key, record), lambda _res: None))

    def clear_cache(self, timeout: float = 3.0) -> bool:
        """Delete all cached lyrics (SEC-12). Thread-safe; returns True on success. Not a PROTOCOL command:
        for the integration layer (e.g. a settings action)."""
        db = self._db
        if db is None or self._stopped:
            return False
        done = threading.Event()
        result = [False]

        def run():
            try:
                result[0] = bool(db.cache.clear())
            finally:
                done.set()

        db._q.put((run, (), lambda _res: None))
        return result[0] if done.wait(timeout) else False

    def command(self, name: str, payload: dict | None) -> dict:
        try:
            return self._command(name, payload)
        except Exception as e:
            log.warning("command failed: %s", type(e).__name__)
            log.debug("command failure detail", exc_info=True)
            return _err(INTERNAL_ERROR)

    # ================================================================== commands

    def _command(self, name, payload) -> dict:
        if not isinstance(name, str) or len(name) > 64:
            return _err(INVALID_ARGUMENT)
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            return _err(INVALID_ARGUMENT)

        if name == "app.get_state":
            if payload:
                return _err(INVALID_ARGUMENT)
            with self._lock:
                data = {k: self._latest.get(ev) for k, ev in EVENT_KEYS.items()}
            return _ok(data)

        if name in ("player.toggle_play_pause", "player.next", "player.previous"):
            if payload:
                return _err(INVALID_ARGUMENT)
            action = name.split(".", 1)[1]
            return self._call(lambda: self._player(action))

        if name == "player.seek":
            if set(payload) != {"position_ms"}:
                return _err(INVALID_ARGUMENT)
            pos = payload["position_ms"]
            if isinstance(pos, bool) or not isinstance(pos, int) or not 0 <= pos <= MAX_SEEK_MS:
                return _err(INVALID_ARGUMENT)
            return self._call(lambda: self._player("seek", pos))

        if name in ("autosync.pack_install", "autosync.pack_cancel", "autosync.pack_remove"):
            if payload:
                return _err(INVALID_ARGUMENT)
            if self._pack is None:
                return _err(NOT_SUPPORTED)
            action = name.rsplit("_", 1)[1]
            if action == "install":
                return _ok(self._pack.install())
            if action == "cancel":
                return _ok(self._pack.cancel(wait=0.0))
            threading.Thread(target=self._pack.remove, name="starlyrics-pack-remove", daemon=True).start()
            return _ok({"removing": True})

        if name == "lyrics.retry":
            if set(payload) != {"track_id"}:
                return _err(INVALID_ARGUMENT)
            tid = payload["track_id"]
            if not isinstance(tid, str) or not 0 < len(tid) <= 128:
                return _err(INVALID_ARGUMENT)
            return self._call(lambda: self._retry(tid))

        return _err(UNKNOWN_COMMAND)

    def _call(self, coro_factory) -> dict:
        loop = self._loop
        if self._stopped or loop is None or not loop.is_running():
            return _err(SESSION_NOT_FOUND)
        if threading.current_thread() is self._thread:
            return _err(INTERNAL_ERROR)  # would deadlock
        fut = asyncio.run_coroutine_threadsafe(coro_factory(), loop)
        try:
            return fut.result(COMMAND_TIMEOUT_S)
        except TimeoutError:
            fut.cancel()
            return _err(INTERNAL_ERROR)

    async def _player(self, action: str, pos: int | None = None) -> dict:
        snap = self._snap
        if snap is None or self._track is None or self._media is None:
            return _err(SESSION_NOT_FOUND)
        allowed = {
            "toggle_play_pause": snap.can_play_pause,
            "next": snap.can_next,
            "previous": snap.can_previous,
            "seek": snap.can_seek,
        }[action]
        if not allowed:
            return _err(NOT_SUPPORTED)
        if action == "seek" and snap.duration_ms is not None and pos > snap.duration_ms:
            return _err(INVALID_ARGUMENT)
        try:
            ok = await asyncio.wait_for(self._media.command(action, pos), MEDIA_CALL_TIMEOUT_S)
        except LookupError:
            return _err(SESSION_NOT_FOUND)
        except asyncio.TimeoutError:
            return _err(INTERNAL_ERROR)
        except Exception as e:
            log.warning("media command %s failed: %s", action, type(e).__name__)
            return _err(INTERNAL_ERROR)
        if self._wake is not None:
            self._wake.set()
        return _ok({}) if ok else _err(NOT_SUPPORTED)

    async def _retry(self, track_id: str) -> dict:
        if self._track is None or track_id != self._track.get("track_id"):
            return _ok({"ignored": True})
        self._start_lyrics(force=True)
        return _ok({"ignored": False})

    # ================================================================== emission

    def _emit(self, name: str, payload: dict | None) -> None:
        if self._stopped:
            return
        if name == "clock.sync" and self._autosync is not None:
            self._autosync.on_clock(payload)
        with self._lock:
            if name in self._latest:
                self._latest[name] = payload
        try:
            self._emit_cb(name, payload)
        except Exception as e:
            log.warning("emit callback failed for %s: %s", name, type(e).__name__)
            log.debug("emit failure detail", exc_info=True)

    def _raise_error(self, payload: dict) -> None:
        self._error_active = True
        self._emit("app.error", payload)

    def _clear_error(self) -> None:
        if self._error_active:
            self._error_active = False
            self._emit("app.error", None)

    def _set_app(self, status: str, message: str | None = None) -> None:
        cur = self._latest.get("app.state") or {}
        if cur.get("status") != status or cur.get("message") != message:
            self._emit("app.state", {"status": status, "message": message})

    # ================================================================== loop thread

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._main())
        except Exception as e:
            log.error("backend loop crashed: %s", type(e).__name__)
            log.debug("crash detail", exc_info=True)
            self._set_app("error", "Backend stopped unexpectedly")
        finally:
            try:
                pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                for t in pending:
                    t.cancel()
                if pending:
                    loop.run_until_complete(asyncio.wait(pending, timeout=0.5))
            except Exception:
                pass
            if self._db is not None:
                self._db.close()
            self._client.close()
            loop.close()

    async def _main(self) -> None:
        self._stop_evt = asyncio.Event()
        self._wake = asyncio.Event()
        if self._stopped:
            return
        self._emit("app.state", {"status": "starting", "message": None})
        cache = LyricsCache(self._cache_dir)
        self._db = _DbWorker(cache)
        await self._db.call(asyncio.get_running_loop(), cache.open)
        if self._media is None:
            self._media = GsmtcMedia()

        while not self._stop_evt.is_set():
            t0 = time.monotonic()
            await self._poll_once()
            if self._stop_evt.is_set():
                break
            hb = self._clock.heartbeat(self._now())
            if hb is not None:
                self._emit("clock.sync", hb)
            delay = max(0.02, self._interval - (time.monotonic() - t0))
            self._wake.clear()
            stop_w = asyncio.ensure_future(self._stop_evt.wait())
            wake_w = asyncio.ensure_future(self._wake.wait())
            await asyncio.wait({stop_w, wake_w}, timeout=delay, return_when=asyncio.FIRST_COMPLETED)
            for f in (stop_w, wake_w):
                f.cancel()
        for t in (self._lyrics_task, self._art_task):
            if t is not None:
                t.cancel()

    async def _poll_once(self) -> None:
        now = self._now()
        try:
            if not self._media_ready and hasattr(self._media, "init"):
                await asyncio.wait_for(self._media.init(), 5.0)
            self._media_ready = True
            snap = await asyncio.wait_for(self._media.poll(now), MEDIA_CALL_TIMEOUT_S)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._poll_failures += 1
            if self._poll_failures in (1, 20) or self._poll_failures % 240 == 0:
                log.warning("media poll failed (%d): %s", self._poll_failures, type(e).__name__)
            if self._poll_failures >= 8:
                self._media_ready = False  # re-initialise the session manager
                self._set_app("error", "Cannot read media sessions")
            return
        self._poll_failures = 0
        self._handle(snap, self._now())

    # ------------------------------------------------------------------ snapshot handling

    def _handle(self, snap: SessionSnapshot | None, now: int) -> None:
        if snap is None or not snap.title:
            self._snap = snap
            if self._track is not None or not self._none_announced:
                self._clear_track()
            self._set_app("no_session")
            return
        self._snap = snap
        key = (snap.session_key, norm(snap.artist), norm(snap.title))
        if key != self._track_key:
            self._new_track(snap, key, now)
            return
        self._set_app("ready")
        self._maybe_update_duration(snap)
        self._emit_playback(snap)
        c = self._clock.update(self._sample(snap), now)
        if c is not None:
            self._emit("clock.sync", c)

    def _clear_track(self) -> None:
        self._cancel_jobs()
        self._clear_error()
        self._track = None
        self._track_key = None
        self._lyrics_status = None
        self._clock.reset(None)
        self._none_announced = True
        self._emit("track.changed", None)
        self._emit("playback.state", None)
        self._sync_info = None
        with self._lock:
            self._latest["lyrics.loaded"] = None
            self._latest["clock.sync"] = None
            self._latest["sync.auto"] = None

    def _cancel_jobs(self) -> None:
        self._lyrics_gen += 1
        for t in (self._lyrics_task, self._art_task):
            if t is not None and not t.done():
                t.cancel()
        self._lyrics_task = self._art_task = None

    def _new_track(self, snap: SessionSnapshot, key: tuple, now: int) -> None:
        self._cancel_jobs()
        self._counter += 1
        h = hashlib.sha1(
            f"{snap.source_app}|{snap.artist}|{snap.title}|{snap.duration_ms}|{self._counter}".encode("utf-8", "replace")
        ).hexdigest()[:16]
        tid = f"t-{h}"
        self._clear_error()
        self._track_key = key
        self._none_announced = False
        self._track = {
            "track_id": tid,
            "title": snap.title,
            "artist": snap.artist,
            "album": snap.album,
            "duration_ms": snap.duration_ms,
            "source_app": snap.source_app,
            "artwork": None,
        }
        log.info("track changed (%s, duration=%s)", snap.source_app, snap.duration_ms)
        log.debug("track: %r / %r", snap.artist, snap.title)
        self._sync_info = {"track_id": tid, "starts_ms": None, "key": None, "cached": None}
        with self._lock:
            self._latest["lyrics.loaded"] = None
            self._latest["clock.sync"] = None
            self._latest["sync.auto"] = None
        self._emit("track.changed", dict(self._track))
        self._set_app("ready")
        self._emit_playback(snap, force=True)
        self._clock.reset(tid)
        c = self._clock.update(self._sample(snap), now)
        if c is not None:
            self._emit("clock.sync", c)
        self._start_lyrics()
        self._art_task = asyncio.ensure_future(self._artwork_job(tid))

    def _maybe_update_duration(self, snap: SessionSnapshot) -> None:
        old = self._track.get("duration_ms")
        new = snap.duration_ms
        if new is None or old == new:
            return
        if old is not None and abs(new - old) <= DURATION_SETTLE_MS:
            return
        self._track = dict(self._track, duration_ms=new)
        self._emit("track.changed", dict(self._track))
        # metadata often arrives before the duration settles (e.g. previous video's end_time): any result
        # computed with a materially different duration may be wrong, so look up again (same track_id)
        if self._lookup_duration is None or abs(new - self._lookup_duration) > RELOOKUP_DURATION_MS:
            self._start_lyrics()

    def _emit_playback(self, snap: SessionSnapshot, force: bool = False) -> None:
        p = {
            "track_id": self._track["track_id"],
            "status": snap.status,
            "can_play_pause": bool(snap.can_play_pause),
            "can_next": bool(snap.can_next),
            "can_previous": bool(snap.can_previous),
            "can_seek": bool(snap.can_seek),
        }
        if force or p != self._latest.get("playback.state"):
            self._emit("playback.state", p)

    @staticmethod
    def _sample(snap: SessionSnapshot) -> TimelineSample:
        return TimelineSample(snap.position_ms, snap.updated_unix_ms, snap.status, snap.rate, snap.duration_ms)

    # ------------------------------------------------------------------ artwork

    async def _artwork_job(self, tid: str) -> None:
        for attempt in range(ARTWORK_RETRIES):
            if attempt:
                await asyncio.sleep(ARTWORK_RETRY_DELAY_S)
            if self._track is None or self._track["track_id"] != tid:
                return
            ref = self._snap.thumbnail_ref if self._snap is not None else None
            if ref is None:
                continue
            try:
                data = await asyncio.wait_for(self._media.read_thumbnail(ref), 3.0)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.debug("thumbnail read failed: %s", type(e).__name__)
                continue
            uri = artwork_data_uri(data)
            if uri is None:
                continue
            if self._track is None or self._track["track_id"] != tid:
                return
            self._track = dict(self._track, artwork=uri)
            self._emit("track.changed", dict(self._track))
            return

    # ------------------------------------------------------------------ lyrics

    def _start_lyrics(self, force: bool = False) -> None:
        if self._track is None:
            return
        self._lyrics_gen += 1
        if self._lyrics_task is not None and not self._lyrics_task.done():
            self._lyrics_task.cancel()
        t = self._track
        self._lookup_duration = t["duration_ms"]
        self._lyrics_status = LOADING
        self._emit("lyrics.loaded", lyrics_payload(t["track_id"], LOADING))
        self._lyrics_task = asyncio.ensure_future(self._lyrics_job(
            t["track_id"], self._lyrics_gen, t["artist"], t["title"], t["duration_ms"], t["source_app"], force))

    async def _arm_autosync(self, tid, gen, status, lines, match, duration, hints=None) -> None:
        """Hand the timed line starts (+ any cached offset for this LRCLIB record) to AutoSync."""
        if self._autosync is None:
            return
        if status not in (WORD_SYNCED, LINE_SYNCED) or not lines or not isinstance(match, dict):
            self._sync_info = {"track_id": tid, "starts_ms": None, "key": None, "cached": None}
            return
        bucket = "na" if not duration else str(int(round(duration / 3000)))
        key = f"{match.get('lrclib_id')}|{bucket}"
        cached = None
        if self._db is not None:
            cached = await self._db.call(asyncio.get_running_loop(), self._db.cache.get_sync, key)
        if not self._current(tid, gen):
            return
        timed = [l for l in lines if isinstance(l.get("start_ms"), int) and isinstance(l.get("end_ms"), int)]
        from .align.live import align_cache_key  # A8 alignment cache
        akey = align_cache_key(match.get("lrclib_id"), timed, duration)
        acached = None
        if self._db is not None:
            acached = await self._db.call(asyncio.get_running_loop(), self._db.cache.get_align, akey)
        if not self._current(tid, gen):
            return
        self._sync_info = {"track_id": tid, "starts_ms": [int(l["start_ms"]) for l in timed],
                           "align_key": akey, "align_cached": acached,
                           "ends_ms": [int(l["end_ms"]) for l in timed], "key": key, "cached": cached,
                           # for the global aligner's template (sung-length estimate, word onset trains)
                           "texts": [str(l.get("text") or "") for l in timed],
                           "word_starts_ms": [[int(w["start_ms"]) for w in (l.get("words") or [])
                                               if isinstance(w.get("start_ms"), int)] for l in timed],
                           "hints": hints or {}, "media_duration_ms": duration,
                           "title": (self._track or {}).get("title") or ""}  # A9: MV titles weight the prior

    def _current(self, tid: str, gen: int) -> bool:
        return (not self._stopped and self._track is not None and self._track["track_id"] == tid
                and self._lyrics_gen == gen)

    async def _lyrics_job(self, tid, gen, artist, title, duration, source, force) -> None:
        loop = asyncio.get_running_loop()
        video = build_plan(artist, title, source).video_like
        key = ("v|" if video else "a|") + cache_key(artist, title, duration)
        if not force and self._db is not None:
            cached = await self._db.call(loop, self._db.cache.get, key)
            if not self._current(tid, gen):
                return
            if cached is not None:
                payload = dict(cached, track_id=tid)
                self._lyrics_status = payload["status"]
                log.info("lyrics from cache: %s", payload["status"])
                self._emit("lyrics.loaded", lyrics_payload(tid, payload["status"], payload.get("lines"), payload.get("match")))
                self._clear_error()
                await self._arm_autosync(tid, gen, payload["status"], payload.get("lines"), payload.get("match"),
                                         duration, cached.get("hints"))
                return
        if not force:
            # SEC-05: page-driven metadata can change every poll; only spend network requests once the
            # track has been stable for LOOKUP_DEBOUNCE_S (the job is cancelled on any track change).
            await asyncio.sleep(LOOKUP_DEBOUNCE_S)
            if not self._current(tid, gen):
                return
        try:
            # SEC-15: bound the user-visible "loading" state even if a lookup thread blocks
            outcome = await asyncio.wait_for(_run_in_daemon(
                loop, self._lookup, artist, title, duration, source, self._client,
                cancelled=lambda: not self._current(tid, gen),
            ), LOOKUP_TIMEOUT_S)
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            log.warning("lookup timed out after %.0f s", LOOKUP_TIMEOUT_S)
            outcome = LookupOutcome(ERROR, [], None, network_error=True)
        except Exception as e:
            log.warning("lookup crashed: %s", type(e).__name__)
            outcome = None
        if not self._current(tid, gen):
            log.info("dropping stale lyrics result")
            return
        if outcome is None:
            status, payload = ERROR, lyrics_payload(tid, ERROR)
        else:
            status, payload = outcome.status, outcome.payload(tid)
        self._lyrics_status = status
        log.info("lyrics: %s (%d requests)", status, getattr(outcome, "requests_made", 0))
        self._emit("lyrics.loaded", payload)
        if status != ERROR:
            self._clear_error()
            await self._arm_autosync(tid, gen, status, payload.get("lines"), payload.get("match"), duration,
                                     getattr(outcome, "hints", None))
        if status == ERROR:
            if outcome is None:
                err = {"code": "LYRICS_LOOKUP_FAILED", "message": "Lyrics lookup failed", "recoverable": True}
            else:
                err = {"code": "LRCLIB_NETWORK_ERROR", "message": "Could not reach lyrics server", "recoverable": True}
            self._raise_error(err)
        elif self._db is not None and not (status == NOT_FOUND and getattr(outcome, "degraded", False)):
            saved = await self._db.call(loop, self._db.cache.put, key,
                                        dict(payload, hints=getattr(outcome, "hints", None) or {}))
            if not saved:  # SEC-14: a failed save is reported, not silently assumed
                log.warning("lyrics result not cached (status %s)", status)
