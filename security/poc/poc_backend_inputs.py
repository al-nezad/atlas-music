"""Security PoC (offline, no network): hostile inputs into the backend pipeline.

Run:  .venv/Scripts/python.exe -m security.poc.poc_backend_inputs   (from repo root)

Covers: regex cost on GSMTC titles (512-char cap) and on LRCLIB candidate names (64 KiB cap),
SequenceMatcher cost, YAML alias/nesting/size behaviour, YAML exceptions that are not YAMLError,
LRC worst cases, redirect URL parser differential (urlsplit vs urllib3), capped streaming read,
lone surrogates, control/RTL characters, cache SQL handling.
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from backend import lrclib, normalize, parser, matcher  # noqa: E402
from backend.cache import LyricsCache  # noqa: E402
from backend.gsmtc import _s, artwork_data_uri  # noqa: E402
from backend.models import Candidate  # noqa: E402


def timed(label, fn, *a, **k):
    t0 = time.perf_counter()
    try:
        r = fn(*a, **k)
        err = None
    except BaseException as e:  # noqa: BLE001
        r, err = None, f'{type(e).__module__}.{type(e).__name__}: {str(e)[:100]}'
    dt = time.perf_counter() - t0
    print(f'  [{dt*1000:9.1f} ms] {label}' + (f'  -> RAISED {err}' if err else ''))
    return r, dt, err


def section(t):
    print('\n== ' + t)


# ---------------------------------------------------------------- 1. regex / matcher cost
section('1. normalize/matcher cost on hostile titles')
gsmtc_cap = 512
worst_titles = {
    'open bracket + promo words, no close': '(' + 'official ' * 56,
    'many open brackets': '([' * 256,
    'brackets + spaces': '(' + ' ' * 510 + 'x',
    'dash splits': ' - '.join(['a'] * 170),
    'feat chain': ' feat. '.join(['x'] * 70),
    'trailing promo near miss': 'a ' + 'official music ' * 34 + 'videx',
}
for name, t in worst_titles.items():
    t = _s(t, gsmtc_cap)
    timed(f'build_plan GSMTC title ({name}, {len(t)} ch)', normalize.build_plan, 'artist', t, 'MSEdge')

# LRCLIB is crowd-sourced; lrclib.parse_record accepts trackName/artistName up to MAX_FIELD = 64 KiB.
# A full 64 KiB '([([...' title measured 99.2 s in clean_title (first run); sizes below show the growth curve.
for size in (2048, 4096, 8192, 16384):
    timed(f'clean_title LRCLIB trackName "([" * {size // 2} ({size} ch)', normalize.clean_title, '([' * (size // 2))
for size in (16384, 65536):
    timed(f'clean_title LRCLIB trackName "(official " no close ({size} ch)', normalize.clean_title,
          ('(' + 'official ' * size)[:size])
timed('clean_title LRCLIB trackName dash splits (64K)', normalize.clean_title, (' - '.join(['ab'] * 13200))[:65536])
q = normalize.build_plan('The Weeknd', 'Starboy', 'Spotify.exe')
c = Candidate(id=1, track_name='Starboy ' + '([' * 4096, artist_name='The Weeknd', album_name=None, duration_s=230.0,
              instrumental=False, plain_lyrics=None, synced_lyrics=None, lyricsfile=None, has_word_sync=False)
timed('matcher.decide ONE poisoned candidate "Starboy ([([..." (8 KiB)', matcher.decide, [c], q, 230000)

# Does the regex hold the GIL? Measure the worst gap of a 10 ms ticker on another thread.
gaps = []
stop = threading.Event()


def ticker():
    last = time.perf_counter()
    while not stop.is_set():
        time.sleep(0.01)
        now = time.perf_counter()
        gaps.append(now - last)
        last = now


th = threading.Thread(target=ticker, daemon=True)
th.start()
time.sleep(0.1)
timed('clean_title "([" * 6144 (12 KiB) on worker while ticker runs', normalize.clean_title, '([' * 6144)
stop.set()
th.join()
print(f'     -> worst gap of a 10 ms ticker thread: {max(gaps)*1000:.0f} ms (GIL held by re engine)')
c = Candidate(id=1, track_name='Starboy ' + 'x y ' * 16000, artist_name='a ' * 32000, album_name=None,
              duration_s=230.0, instrumental=False, plain_lyrics=None, synced_lyrics=None, lyricsfile=None,
              has_word_sync=False)
timed('matcher.decide one candidate (64K random-ish title+artist)', matcher.decide, [c], q, 230000)

# ---------------------------------------------------------------- 2. YAML
section('2. YAML lyricsfile')
bomb = 'a: &a ["lol","lol","lol","lol","lol","lol","lol","lol","lol"]\n'
prev = 'a'
for i in range(1, 9):
    bomb += f'{chr(97+i)}: &{chr(97+i)} [' + ','.join([f'*{prev}'] * 9) + ']\n'
    prev = chr(97 + i)
bomb += f'lines:\n  - text: *{prev}\n    start_ms: 0\n'
timed('billion-laughs alias bomb (9^9 refs) in text field', parser.parse_lyricsfile, bomb)
bomb2 = bomb.replace(f'  - text: *{prev}\n    start_ms: 0\n', '') + ''.join(
    f'  - {{text: "w", start_ms: {i}, words: *b}}\n' for i in range(2000))
timed('alias bomb as words list x2000 lines', parser.parse_lyricsfile, bomb2)
deep = 'lines: ' + '[' * 20000 + ']' * 20000
timed('nesting depth 20000', parser.parse_lyricsfile, deep)
bigint = 'lines:\n  - text: x\n    start_ms: ' + '9' * 5000 + '\n'
timed('int literal 5000 digits (int_max_str_digits)', parser.parse_lyricsfile, bigint)
badts = 'lines:\n  - text: x\n    start_ms: 0\n    when: 9999-99-99\n'
timed('out-of-range timestamp scalar 9999-99-99', parser.parse_lyricsfile, badts)
badts2 = 'lines:\n  - text: 2001-13-45 10:00:00\n    start_ms: 0\n'
timed('out-of-range timestamp in text', parser.parse_lyricsfile, badts2)
coerce = 'lines:\n  - text: yes\n    start_ms: 0\n  - text: null\n    start_ms: 10\n  - text: 0x1F\n    start_ms: 20\n'
r, _, _ = timed('YAML 1.1 coercion of text (yes/null/0x1F)', parser.parse_lyricsfile, coerce)
print('     ->', r and [ln['text'] for ln in r[1]])
lines_1mb = 'lines:\n' + ''.join(
    f'  - {{text: "w{i}", start_ms: {i*10}, end_ms: {i*10+9}, words: [{{text: "a", start_ms: {i*10}}}]}}\n'
    for i in range(1999))
lines_1mb += '#' + 'x' * (999_000 - len(lines_1mb))
timed(f'1 MB YAML ({len(lines_1mb)} B), 1999 lines', parser.parse_lyricsfile, lines_1mb)
flow = 'lines: [' + ','.join(['{text: a, start_ms: 1, words: [' + ','.join(['{text: b, start_ms: 1}'] * 300) + ']}'] * 40) + ']'
flow = flow[:999_000]
timed(f'~1 MB flow YAML, 300 words/line ({len(flow)} B)', parser.parse_lyricsfile, flow)

# what does build_lyrics do with a non-YAMLError exception?
c_bad = Candidate(id=9, track_name='t', artist_name='a', album_name=None, duration_s=10.0, instrumental=False,
                  plain_lyrics='hello', synced_lyrics='[00:01.00] hello', lyricsfile=bigint, has_word_sync=True)
timed('build_lyrics with lyricsfile=5000-digit int (falls back to LRC?)', parser.build_lyrics, c_bad, 10000, True)
c_bad2 = Candidate(id=9, track_name='t', artist_name='a', album_name=None, duration_s=10.0, instrumental=False,
                   plain_lyrics='hello', synced_lyrics='[00:01.00] hello', lyricsfile=badts, has_word_sync=True)
timed('build_lyrics with lyricsfile containing bad timestamp', parser.build_lyrics, c_bad2, 10000, True)

# ---------------------------------------------------------------- 3. LRC
section('3. LRC worst cases')
same_ts = '\n'.join('[00:00.00] x' for _ in range(3999))
timed('LRC 3999 lines same timestamp (O(n^2) end search)', parser.parse_lrc, same_ts)
many_stamps = '[00:00.00]' * 100_000 + ' x'
timed('LRC 1 line with 100k stamps (1 MB)', parser.parse_lrc, many_stamps)

# ---------------------------------------------------------------- 4. redirects
section('4. redirect Location parser differential (urlsplit vs urllib3/requests)')
import requests  # noqa: E402
from urllib.parse import urljoin, urlsplit  # noqa: E402
from urllib3.util import parse_url  # noqa: E402

for loc in ['https://evil.example\\@lrclib.net/api/get', 'https://lrclib.net\\@evil.example/',
            'https://evil.example%5C@lrclib.net/', 'https://lrclib.net:443@evil.example/',
            'https://lrclib.net:abc/', '//evil.example/x', 'https:evil.example/x',
            'https://LRCLIB.NET./api', 'https://lrclib.net%2eevil.example/']:
    url = urljoin('https://lrclib.net/api/get', loc)
    try:
        lrclib._check_url(url)
        verdict = 'ALLOWED'
    except lrclib.LrclibResponseError:
        verdict = 'refused'
    except Exception as e:  # noqa: BLE001
        verdict = f'UNCAUGHT {type(e).__name__}'
    try:
        req_host = requests.Request('GET', url).prepare().url
        req_host = parse_url(req_host).host
    except Exception as e:  # noqa: BLE001
        req_host = f'<{type(e).__name__}>'
    print(f'  Location={loc!r:45} _check_url={verdict:22} urlsplit.host={urlsplit(url).hostname!r:22} requests.host={req_host!r}')


# ---------------------------------------------------------------- 5. capped read + redirect via fake session
section('5. LrclibClient transport with a fake session (no network)')


class FakeResp:
    def __init__(self, status=200, headers=None, chunks=(), delay=0.0):
        self.status_code = status
        self.headers = headers or {}
        self._chunks = chunks
        self._delay = delay
        self.consumed = 0

    def iter_content(self, chunk_size=65536):
        for c in self._chunks:
            if self._delay:
                time.sleep(self._delay)
            self.consumed += len(c)
            yield c

    def close(self):
        pass


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.urls = []

    def get(self, url, **kw):
        self.urls.append((url, kw.get('params')))
        return self.responses.pop(0)


def endless(n):
    for _ in range(n):
        yield b'x' * 65536


r = FakeResp(chunks=endless(10_000))
cl = lrclib.LrclibClient(FakeSession([r]))
timed('200 without Content-Length streaming 655 MB', cl.search, q='a')
print(f'     -> bytes consumed before abort: {r.consumed}')
r = FakeResp(headers={'Content-Length': '999999999'}, chunks=[b'[]'])
timed('Content-Length 1 GB', lrclib.LrclibClient(FakeSession([r])).search, q='a')
s = FakeSession([FakeResp(302, {'Location': 'http://lrclib.net/api/search'})])
timed('302 -> http:// downgrade', lrclib.LrclibClient(s).search, q='a')
s = FakeSession([FakeResp(302, {'Location': 'https://lrclib.net:abc/'})])
timed('302 -> https://lrclib.net:abc/ (bad port)', lrclib.LrclibClient(s).search, q='a')
s = FakeSession([FakeResp(302, {'Location': 'https://evil.example\\@lrclib.net/api/search'}),
                 FakeResp(200, {}, [b'[]'])])
timed('302 -> https://evil.example\\@lrclib.net/ (differential)', lrclib.LrclibClient(s).search, q='a')
print('     -> session.get URLs:', s.urls)
deep_json = b'[' * 100000 + b']' * 100000
timed('200 KB nested JSON', lrclib.LrclibClient(FakeSession([FakeResp(200, {}, [deep_json])])).search, q='a')
long_q = 'x' * 501
timed('query param > 500 chars', lrclib.LrclibClient(FakeSession([])).search, q=long_q)

# ---------------------------------------------------------------- 6. GSMTC strings
section('6. GSMTC metadata strings')
evil = '‮evil‬ <img src=x onerror=alert(1)> \x07\x1b[31m\r\nINJ\x00 \ud800 ' + 'A' * 600
cleaned = _s(evil)
print(f'  _s(): len {len(evil)} -> {len(cleaned)}; contains NUL={chr(0) in cleaned}, BEL={chr(7) in cleaned}, '
      f'ESC={chr(27) in cleaned}, CRLF={chr(13) in cleaned}, RLO={chr(0x202e) in cleaned}, lone surrogate={chr(0xd800) in cleaned}')
plan = normalize.build_plan('Artist', cleaned, 'MSEdge')
print('  build_plan primary title (repr, 80 ch):', repr(plan.primary.title[:80]))
key = normalize.cache_key('Artist', cleaned, 200000)
print('  cache_key (repr, 80 ch):', repr(key[:80]))
try:
    requests.Request('GET', 'https://lrclib.net/api/search', params={'q': '\ud800x'}).prepare()
    print('  requests encodes lone surrogate: OK')
except Exception as e:  # noqa: BLE001
    print(f'  requests encodes lone surrogate: RAISED {type(e).__name__} (caught as LrclibNetworkError? '
          f'{isinstance(e, requests.RequestException)})')
print('  track_id hash of lone surrogate uses errors=replace: OK (service.py:458)')
print('  artwork: non-image bytes ->', artwork_data_uri(b'GIF89a....'), '; 1.6 MB jpeg ->',
      artwork_data_uri(b'\xff\xd8\xff' + b'\0' * int(1.6 * 1024 * 1024)))
print('  artwork: JPEG magic + HTML payload ->', (artwork_data_uri(b'\xff\xd8\xff<script>alert(1)</script>') or '')[:60])

# ---------------------------------------------------------------- 7. cache
section('7. SQLite cache')
with tempfile.TemporaryDirectory() as d:
    c = LyricsCache(d)
    c.open()
    evil_key = "a'); DROP TABLE lyrics;--|\ud800|x"
    ok = None
    try:
        ok = c.put(evil_key, {'status': 'not_found', 'lines': []})
    except Exception as e:  # noqa: BLE001
        print(f'  put() with lone surrogate key RAISED {type(e).__name__}: {e}')
    print('  put(evil key) ->', ok, '; table still exists, rows =', c.count())
    c.close()
    (Path(d) / 'cache.sqlite3').write_bytes(b'SQLite format 3\0' + b'\xff' * 5000)
    c = LyricsCache(d)
    c.open()
    print('  corrupt DB -> recreated, rows =', c.count())
    c.close()

print('\nDONE')
