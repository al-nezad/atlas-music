"""Minimal hardened LRCLIB HTTP client (blocking; call from an executor thread).

HTTPS to the fixed host lrclib.net only, TLS verification on, (4 s connect, 8 s read) timeouts plus an
overall 15 s body deadline checked after every socket read, redirects never followed (any 3xx is an
error), response body capped at 2 MB while streaming, JSON types validated, names truncated/sanitized,
and a global token bucket (burst 6, then 0.6 req/s) shared by all lookups.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from typing import Callable

import requests
import urllib3

from .models import Candidate
from .normalize import fix_surrogates, sanitize_text

log = logging.getLogger("starlyrics.backend.lrclib")

HOST = "lrclib.net"
BASE = f"https://{HOST}"
USER_AGENT = "StarLyrics/0.1 (desktop lyrics visualizer)"
TIMEOUT = (4, 8)
TOTAL_DEADLINE_S = 15.0
MAX_BYTES = 2 * 1024 * 1024
MAX_RESULTS = 50
MAX_NAME = 512  # SEC-01: artist / title / album are truncated to this before any regex/difflib work
MAX_FIELD = 64 * 1024  # names longer than this are rejected outright
RATE_CAPACITY = 6  # SEC-05: at most 6 requests per 10 s across all lookups
RATE_PERIOD_S = 10.0
RATE_MAX_WAIT_S = 12.0
MAX_LYRICS_FIELD = 1_000_000


class LrclibError(Exception):
    pass


class LrclibNetworkError(LrclibError):
    """Transport failure / timeout / 429 / 5xx: recoverable, worth a retry later."""


class LrclibResponseError(LrclibError):
    """Response was received but is unusable (oversize, bad JSON, wrong types, foreign redirect)."""


class LrclibClient:
    def __init__(self, session: requests.Session | None = None, *, max_bytes: int = MAX_BYTES,
                 bucket: "TokenBucket | None" = None):
        self._session = session
        self._max_bytes = max_bytes
        self._bucket = bucket or _GLOBAL_BUCKET

    def _sess(self) -> requests.Session:
        if self._session is None:
            s = requests.Session()
            s.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
            s.trust_env = True  # respect system proxies; TLS verification stays on
            self._session = s
        return self._session

    def close(self) -> None:
        if self._session is not None:
            try:
                self._session.close()
            except Exception:
                pass

    # ---------------------------------------------------------------- public API

    def get(self, artist: str, title: str, duration_s: int | None = None, album: str | None = None) -> list[Candidate]:
        params = {"artist_name": artist, "track_name": title}
        if album:
            params["album_name"] = album
        if duration_s:
            params["duration"] = str(int(duration_s))
        data = self._request("/api/get", params, allow_404=True)
        if data is None:
            return []
        c = parse_record(data)
        if c is None:
            raise LrclibResponseError("invalid record")
        return [c]

    def search(self, *, q: str | None = None, track_name: str | None = None, artist_name: str | None = None) -> list[Candidate]:
        params = {}
        if q:
            params["q"] = q
        if track_name:
            params["track_name"] = track_name
        if artist_name:
            params["artist_name"] = artist_name
        if not params:
            return []
        data = self._request("/api/search", params)
        if not isinstance(data, list):
            raise LrclibResponseError("search result not a list")
        out = []
        for row in data[:MAX_RESULTS]:
            c = parse_record(row)
            if c is not None:
                out.append(c)
        return out

    # ---------------------------------------------------------------- transport

    def _request(self, path: str, params: dict, *, allow_404: bool = False):
        for v in params.values():
            if not isinstance(v, str) or len(v) > 500:
                raise LrclibResponseError("bad query parameter")
        params = {k: fix_surrogates(v) for k, v in params.items()}  # SEC-04: never UnicodeEncodeError
        deadline = time.monotonic() + TOTAL_DEADLINE_S
        try:
            resp = self._sess().get(
                BASE + path, params=params, timeout=TIMEOUT, verify=True, allow_redirects=False, stream=True,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            )
        except requests.exceptions.SSLError as e:
            raise LrclibNetworkError(f"tls: {type(e).__name__}") from None
        except requests.RequestException as e:
            raise LrclibNetworkError(type(e).__name__) from None
        except (ValueError, UnicodeError) as e:
            raise LrclibResponseError(f"request: {type(e).__name__}") from None
        try:
            status = int(resp.status_code)
            if 300 <= status < 400:
                # SEC-03: the API never needs redirects; following them invites host-check parser bugs
                raise LrclibResponseError("redirect refused")
            if status == 404 and allow_404:
                return None
            if status == 429 or status >= 500:
                raise LrclibNetworkError(f"http {status}")
            if status != 200:
                raise LrclibResponseError(f"http {status}")
            body = self._read_capped(resp, deadline)
        finally:
            try:
                resp.close()
            except Exception:
                pass
        try:
            return json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise LrclibResponseError("invalid json") from None

    def _read_capped(self, resp, deadline: float) -> bytes:
        cl = resp.headers.get("Content-Length")
        if cl is not None:
            try:
                too_big = int(cl) > self._max_bytes
            except ValueError:
                too_big = False
            if too_big:
                raise LrclibResponseError("response too large")
        buf = bytearray()
        raw = getattr(resp, "raw", None)
        read1 = getattr(raw, "read1", None)
        try:
            if callable(read1):
                # SEC-15: read1 returns whatever has arrived (>= 1 byte), so the overall deadline is
                # checked after every socket read; iter_content(64 KiB) would block until 64 KiB arrived.
                while True:
                    if time.monotonic() > deadline:
                        raise LrclibNetworkError("deadline exceeded")
                    chunk = read1(65536, decode_content=True)
                    if not chunk:
                        break
                    buf += chunk
                    if len(buf) > self._max_bytes:
                        raise LrclibResponseError("response too large")
                if time.monotonic() > deadline:
                    raise LrclibNetworkError("deadline exceeded")
            else:
                for chunk in resp.iter_content(chunk_size=65536):
                    if chunk:
                        buf += chunk
                    if len(buf) > self._max_bytes:
                        raise LrclibResponseError("response too large")
                    if time.monotonic() > deadline:
                        raise LrclibNetworkError("deadline exceeded")
        except (requests.RequestException, urllib3.exceptions.HTTPError, OSError) as e:
            raise LrclibNetworkError(type(e).__name__) from None
        return bytes(buf)

    # ---------------------------------------------------------------- politeness (SEC-05)

    def acquire(self, cancelled: Callable[[], bool] = lambda: False, max_wait_s: float = RATE_MAX_WAIT_S) -> bool:
        """Take one request token; waits (checking `cancelled`) when the bucket is empty.
        Returns False if cancelled while waiting; raises LrclibNetworkError if the wait is too long."""
        return self._bucket.acquire(cancelled, max_wait_s)


class TokenBucket:
    """Global request budget: RATE_CAPACITY requests per RATE_PERIOD_S, refilled continuously."""

    def __init__(self, capacity: int = 6, period_s: float = 10.0, now: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self._cap = float(capacity)
        self._rate = capacity / period_s
        self._tokens = float(capacity)
        self._now = now
        self._sleep = sleep
        self._t = now()
        self._lock = threading.Lock()

    def _take(self) -> float:
        """Take a token if available (returns 0) else return seconds until one is available."""
        with self._lock:
            t = self._now()
            self._tokens = min(self._cap, self._tokens + (t - self._t) * self._rate)
            self._t = t
            if self._tokens >= 1.0:
                self._tokens -= 1.0
                return 0.0
            return (1.0 - self._tokens) / self._rate

    def acquire(self, cancelled: Callable[[], bool] = lambda: False, max_wait_s: float = 12.0) -> bool:
        waited = 0.0
        while True:
            if cancelled():
                return False
            need = self._take()
            if need <= 0:
                return True
            if waited >= max_wait_s:
                raise LrclibNetworkError("rate limited")
            step = min(need, 0.1)
            self._sleep(step)
            waited += step


def _opt_str(v, cap: int) -> str | None:
    if v is None:
        return None
    if not isinstance(v, str) or len(v) > cap:
        raise TypeError
    return v


def parse_record(d) -> Candidate | None:
    """Validate one LRCLIB record; None if malformed."""
    if not isinstance(d, dict):
        return None
    try:
        rid = d.get("id")
        if isinstance(rid, bool) or not isinstance(rid, int) or rid < 0:
            return None
        track = d.get("trackName", d.get("name"))
        artist = d.get("artistName")
        if not isinstance(track, str) or not isinstance(artist, str) or not track.strip():
            return None
        if len(track) > MAX_FIELD or len(artist) > MAX_FIELD:
            return None
        album = _opt_str(d.get("albumName"), MAX_FIELD)
        dur = d.get("duration")
        if isinstance(dur, bool) or (dur is not None and not isinstance(dur, (int, float))):
            return None
        if dur is not None and not (0 < dur < 24 * 3600):
            dur = None
        inst = d.get("instrumental", False)
        if not isinstance(inst, bool):
            return None
        plain = _opt_str(d.get("plainLyrics"), MAX_LYRICS_FIELD)
        synced = _opt_str(d.get("syncedLyrics"), MAX_LYRICS_FIELD)
        lf = _opt_str(d.get("lyricsfile"), MAX_LYRICS_FIELD)
        hws = d.get("hasWordSync", False)
        if not isinstance(hws, bool):
            hws = False
    except TypeError:
        return None
    # SEC-01/SEC-04: names are truncated (not rejected, so long real titles still match) and sanitized
    # before any regex or difflib work; lyric bodies only get lone surrogates replaced.
    track = sanitize_text(track, MAX_NAME)
    artist = sanitize_text(artist, MAX_NAME)
    album = sanitize_text(album, MAX_NAME) if album else album
    if not track:
        return None
    plain, synced, lf = (fix_surrogates(x) if x else x for x in (plain, synced, lf))
    return Candidate(
        id=rid, track_name=track, artist_name=artist, album_name=album,
        duration_s=float(dur) if dur is not None else None, instrumental=inst,
        plain_lyrics=plain or None, synced_lyrics=synced or None, lyricsfile=lf or None,
        has_word_sync=hws and bool(lf),
    )


_GLOBAL_BUCKET = TokenBucket(RATE_CAPACITY, RATE_PERIOD_S)
