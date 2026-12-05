"""Shared LRCLIB access for the eval tools: on-disk cache + cross-process throttle (<= 1 req / 1.2 s).

`CachedClient` subclasses the real backend `LrclibClient` and only overrides `_request`, so the backend's
validation/parsing (`parse_record`) is exercised unchanged. Use it for the song-list builder, the B1/B2
fetcher, B2 `lookup()` replays and as `LyricsService(client=...)` in the live harness.

`offline=True` never touches the network: a cache miss raises LrclibNetworkError (B2 replay).
"""

from __future__ import annotations

import gzip
import hashlib
import json
import msvcrt
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.lrclib import LrclibClient, LrclibNetworkError, TokenBucket  # noqa: E402

EVAL_DIR = ROOT / ".eval"
CACHE_DIR = EVAL_DIR / "lrclib_cache"
THROTTLE_FILE = EVAL_DIR / "lrclib_throttle.lock"
MIN_INTERVAL_S = 1.25  # spec: <= 1 req / 1.2 s (small margin)
BACKOFF_S = (30, 60, 120, 300)

_MISS = object()


def cache_key(path: str, params: dict) -> str:
    s = path + "?" + json.dumps(sorted((k, str(v)) for k, v in params.items()), ensure_ascii=True)
    return hashlib.sha1(s.encode("utf-8")).hexdigest()


def cache_path(path: str, params: dict) -> Path:
    k = cache_key(path, params)
    return CACHE_DIR / k[:2] / f"{k}.json.gz"


def cache_get(path: str, params: dict):
    p = cache_path(path, params)
    if not p.exists():
        return _MISS
    try:
        with gzip.open(p, "rt", encoding="utf-8") as f:
            rec = json.load(f)
        return rec["data"]
    except Exception:
        return _MISS


def cache_put(path: str, params: dict, data) -> None:
    p = cache_path(path, params)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp%d" % os.getpid())
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump({"path": path, "params": params, "data": data, "t": time.time()}, f, ensure_ascii=False)
    os.replace(tmp, p)


def throttle_wait(lock_file: Path = THROTTLE_FILE, interval_s: float = MIN_INTERVAL_S) -> None:
    """Cross-process: block until >= interval_s since the last request of any eval process (per lock file)."""
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_file, "a+b") as f:
        f.seek(0)
        while True:
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
                break
            except OSError:
                time.sleep(0.05)
        try:
            f.seek(0)
            raw = f.read().decode("ascii", "ignore").strip()
            try:
                last = float(raw.splitlines()[-1]) if raw else 0.0
            except ValueError:
                last = 0.0
            wait = last + interval_s - time.time()
            if wait > 0:
                time.sleep(wait)
            f.seek(0)
            f.truncate()
            f.write(f"{time.time():.3f}".encode("ascii"))
            f.flush()
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


class CachedClient(LrclibClient):
    def __init__(self, *, offline: bool = False, max_retries: int = 4):
        # private generous bucket: the cross-process file throttle is the real limiter
        super().__init__(bucket=TokenBucket(capacity=1000, period_s=1.0))
        self.offline = offline
        self.max_retries = max_retries
        self.hits = 0
        self.misses = 0

    def _request(self, path: str, params: dict, *, allow_404: bool = False):
        params = {k: v for k, v in params.items()}
        got = cache_get(path, params)
        if got is not _MISS:
            self.hits += 1
            return got
        if self.offline:
            raise LrclibNetworkError("offline cache miss")
        self.misses += 1
        for attempt in range(self.max_retries + 1):
            throttle_wait()
            try:
                data = super()._request(path, params, allow_404=allow_404)
            except LrclibNetworkError as e:
                msg = str(e)
                if attempt < self.max_retries and ("429" in msg or "http 5" in msg or "Timeout" in msg
                                                   or "Connection" in msg or "deadline" in msg):
                    time.sleep(BACKOFF_S[min(attempt, len(BACKOFF_S) - 1)] if "429" in msg else 5 * (attempt + 1))
                    continue
                raise
            cache_put(path, params, data)
            return data
        raise LrclibNetworkError("retries exhausted")

    def raw_search(self, **params):
        """Uncapped raw JSON list (dicts) for analysis; same cache entries as search()."""
        return self._request("/api/search", {k: v for k, v in params.items() if v})
