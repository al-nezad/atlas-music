"""Minimal hardened LRCLIB HTTP client (blocking; call from an executor thread).

HTTPS to the fixed host lrclib.net only, TLS verification on, (4 s connect, 8 s read) timeouts plus an
overall deadline, redirects followed manually only within https://lrclib.net, response body capped at
2 MB while streaming, JSON types validated before use.
"""

from __future__ import annotations

import json
import logging
import time
from urllib.parse import urljoin, urlsplit

import requests

from .models import Candidate

log = logging.getLogger("starlyrics.backend.lrclib")

HOST = "lrclib.net"
BASE = f"https://{HOST}"
USER_AGENT = "StarLyrics/0.1 (desktop lyrics visualizer)"
TIMEOUT = (4, 8)
TOTAL_DEADLINE_S = 15.0
MAX_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 3
MAX_RESULTS = 50
MAX_FIELD = 64 * 1024  # artist / title / album strings
MAX_LYRICS_FIELD = 1_000_000


class LrclibError(Exception):
    pass


class LrclibNetworkError(LrclibError):
    """Transport failure / timeout / 429 / 5xx: recoverable, worth a retry later."""


class LrclibResponseError(LrclibError):
    """Response was received but is unusable (oversize, bad JSON, wrong types, foreign redirect)."""


class LrclibClient:
    def __init__(self, session: requests.Session | None = None, *, max_bytes: int = MAX_BYTES):
        self._session = session
        self._max_bytes = max_bytes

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
        url = BASE + path
        deadline = time.monotonic() + TOTAL_DEADLINE_S
        sess = self._sess()
        for _ in range(MAX_REDIRECTS + 1):
            _check_url(url)
            try:
                resp = sess.get(
                    url, params=params, timeout=TIMEOUT, verify=True, allow_redirects=False, stream=True,
                    headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                )
            except requests.exceptions.SSLError as e:
                raise LrclibNetworkError(f"tls: {type(e).__name__}") from None
            except requests.RequestException as e:
                raise LrclibNetworkError(type(e).__name__) from None
            try:
                status = int(resp.status_code)
                if status in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("Location") or ""
                    url = urljoin(url, loc)
                    _check_url(url)  # raises for foreign host / non-https
                    params = None  # already encoded in Location
                    continue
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
        raise LrclibResponseError("too many redirects")

    def _read_capped(self, resp, deadline: float) -> bytes:
        cl = resp.headers.get("Content-Length")
        if cl is not None:
            try:
                if int(cl) > self._max_bytes:
                    raise LrclibResponseError("response too large")
            except ValueError:
                pass
        buf = bytearray()
        try:
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                buf += chunk
                if len(buf) > self._max_bytes:
                    raise LrclibResponseError("response too large")
                if time.monotonic() > deadline:
                    raise LrclibNetworkError("deadline exceeded")
        except requests.RequestException as e:
            raise LrclibNetworkError(type(e).__name__) from None
        return bytes(buf)


def _check_url(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme != "https" or (parts.hostname or "").lower() != HOST or parts.port not in (None, 443):
        raise LrclibResponseError("redirect to foreign host refused")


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
    return Candidate(
        id=rid, track_name=track, artist_name=artist, album_name=album,
        duration_s=float(dur) if dur is not None else None, instrumental=inst,
        plain_lyrics=plain or None, synced_lyrics=synced or None, lyricsfile=lf or None,
        has_word_sync=hws and bool(lf),
    )
