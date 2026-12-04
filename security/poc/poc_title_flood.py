"""Security PoC (offline): a web page that rewrites navigator.mediaSession.metadata.title on every tick.

Any browser tab can publish arbitrary GSMTC metadata. This drives the REAL LyricsService (real lookup()
and real LrclibClient) with a fake GSMTC source whose title changes every 250 ms poll, and a fake HTTP
session (1.5 s latency, empty search results) that only counts requests. No network, no WinRT.

Run: .venv/Scripts/python.exe -m security.poc.poc_title_flood
"""
from __future__ import annotations

import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from backend.lrclib import LrclibClient  # noqa: E402
from backend.models import SessionSnapshot  # noqa: E402
from backend.service import LyricsService  # noqa: E402
from backend.cache import LyricsCache  # noqa: E402

import os
RUN_S = float(os.environ.get('POC_RUN_S', '10'))
LATENCY_S = float(os.environ.get("POC_LATENCY", "1.5"))
FLIP_EVERY = int(os.environ.get("POC_FLIP_EVERY", "1"))  # polls (250 ms) per title change


class Resp:
    status_code = 200
    headers = {}

    def iter_content(self, chunk_size=65536):
        yield b'[]'

    def close(self):
        pass


class CountingSession:
    def __init__(self):
        self.n = 0
        self.inflight = 0
        self.peak_inflight = 0
        self.lock = threading.Lock()
        self.queries = []

    def get(self, url, params=None, **kw):
        with self.lock:
            self.n += 1
            self.inflight += 1
            self.peak_inflight = max(self.peak_inflight, self.inflight)
            if len(self.queries) < 6:
                self.queries.append(params)
        time.sleep(LATENCY_S)
        with self.lock:
            self.inflight -= 1
        return Resp()

    def close(self):
        pass


class FlippingMedia:
    """Fake GSMTC: 'MSEdge' session whose title changes on every poll (page-controlled metadata)."""

    def __init__(self):
        self.i = 0

    async def init(self):
        pass

    async def poll(self, now_ms):
        self.i += 1
        return SessionSnapshot(session_key='MSEdge', source_app='MSEdge', title=f'Attacker title {self.i // FLIP_EVERY}',
                               artist='Some Channel', album='', duration_ms=200000, position_ms=1000,
                               updated_unix_ms=now_ms, status='playing', rate=1.0, can_play_pause=True)

    async def read_thumbnail(self, ref):
        return None

    async def command(self, action, position_ms=None):
        return True


def main():
    sess = CountingSession()
    tmp = tempfile.mkdtemp(prefix='starlyrics-secpoc-flood-')
    events = {'track.changed': 0, 'lyrics.loaded': 0}

    def emit(name, payload):
        if name in events:
            events[name] += 1

    svc = LyricsService(emit, Path(tmp), media=FlippingMedia(), client=LrclibClient(sess))
    t0_threads = threading.active_count()
    peak_threads = t0_threads
    svc.start()
    end = time.monotonic() + RUN_S
    while time.monotonic() < end:
        peak_threads = max(peak_threads, threading.active_count())
        time.sleep(0.05)
    svc.stop()
    time.sleep(LATENCY_S + 0.5)
    c = LyricsCache(tmp)
    c.open()
    rows = c.count()
    c.close()
    print(f'run {RUN_S:.0f} s, title changes every {FLIP_EVERY * 250} ms, fake LRCLIB latency {LATENCY_S} s')
    print(f'  track.changed events      : {events["track.changed"]}')
    print(f'  HTTP requests to lrclib   : {sess.n}  ({sess.n / RUN_S:.1f} req/s)')
    print(f'  peak concurrent requests  : {sess.peak_inflight}')
    print(f'  python threads before/peak: {t0_threads} / {peak_threads}')
    print(f'  not_found rows written to cache: {rows}')
    print(f'  first queries sent: {sess.queries[:3]}')


if __name__ == '__main__':
    main()
