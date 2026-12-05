"""Resumable, SHA-256 verified, cancellable downloads (blocking; run on the pack installer thread)."""

from __future__ import annotations

import hashlib
import logging
import threading
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

import requests

log = logging.getLogger("starlyrics.backend.runtime.fetch")

USER_AGENT = "StarLyrics/1.0 (desktop lyrics visualizer; auto-sync pack)"
TIMEOUT = (10, 60)
CHUNK = 1 << 20
NET_CHUNK = 256 << 10  # on a dropped connection at most this much is lost before resuming


class FetchError(Exception):
    pass


class Cancelled(Exception):
    pass


def sha256_file(path: Path, cancel: threading.Event | None = None) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            b = f.read(CHUNK)
            if not b:
                return h.hexdigest()
            h.update(b)


def _host_ok(url: str, allowed: frozenset[str], allow_http: frozenset[str]) -> bool:
    p = urlsplit(url)
    host = (p.hostname or "").lower()
    if p.scheme == "https":
        return host in allowed
    return p.scheme == "http" and host in allow_http


def fetch(url: str, dest: Path, sha256: str, size: int, *, allowed: frozenset[str],
          cancel: threading.Event, progress: Callable[[int], None] = lambda n: None,
          session: requests.Session | None = None, allow_http: frozenset[str] = frozenset()) -> Path:
    """Download to `dest` (resuming from `dest.part`), verify size + sha256, then rename atomically.
    `progress(n)` is called with newly received byte counts. A finished, verified file is reused."""
    dest = Path(dest)
    ok_marker = dest.with_name(dest.name + ".ok")
    if dest.is_file() and ok_marker.is_file() and ok_marker.read_text().strip() == sha256:
        progress(size)
        return dest
    if not _host_ok(url, allowed, allow_http):
        raise FetchError("download host not allowed")
    part = dest.with_name(dest.name + ".part")
    dest.parent.mkdir(parents=True, exist_ok=True)
    have = part.stat().st_size if part.is_file() else 0
    if have > size:
        part.unlink()
        have = 0
    sess = session or requests.Session()
    headers = {"User-Agent": USER_AGENT}
    if 0 < have < size:
        headers["Range"] = f"bytes={have}-"
    if have < size:
        try:
            resp = sess.get(url, headers=headers, stream=True, timeout=TIMEOUT, allow_redirects=True, verify=True)
        except requests.RequestException as e:
            raise FetchError(f"network: {type(e).__name__}") from None
        try:
            if not _host_ok(resp.url, allowed, allow_http):
                raise FetchError("redirected to a host that is not allowed")
            if resp.status_code == 206 and have:
                mode = "ab"
            elif resp.status_code == 200:
                mode, have = "wb", 0  # server ignored the range: start over
            elif resp.status_code == 416 and have == size:
                mode = None
            else:
                raise FetchError(f"http {resp.status_code}")
            progress(have)
            if mode:
                with open(part, mode) as f:
                    for chunk in resp.iter_content(NET_CHUNK):
                        if cancel.is_set():
                            raise Cancelled()
                        if not chunk:
                            continue
                        have += len(chunk)
                        if have > size:
                            raise FetchError("download larger than pinned size")
                        f.write(chunk)
                        progress(len(chunk))
        except requests.RequestException as e:
            raise FetchError(f"network: {type(e).__name__}") from None
        finally:
            resp.close()
    else:
        progress(have)
    if part.stat().st_size != size:
        raise FetchError("download incomplete")
    digest = sha256_file(part, cancel)
    if digest != sha256:
        part.unlink(missing_ok=True)  # corrupt or tampered: never resume from it
        raise FetchError(f"sha256 mismatch for {dest.name}")
    part.replace(dest)
    ok_marker.write_text(sha256)
    return dest
