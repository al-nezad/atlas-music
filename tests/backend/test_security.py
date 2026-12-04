"""Regression tests for security/AUDIT.md findings SEC-01..05 and SEC-15 (no network, no WinRT)."""

import asyncio
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import requests

from backend import lrclib as lrclib_mod
from backend import service as service_mod
from backend.cache import LyricsCache
from backend.gsmtc import _s
from backend.lookup import lookup
from backend.lrclib import (
    MAX_NAME, LrclibClient, LrclibNetworkError, TokenBucket, parse_record,
)
from backend.matcher import decide
from backend.models import ERROR, LINE_SYNCED, NOT_FOUND, LookupOutcome
from backend.normalize import build_plan, clean_title
from backend.parser import ParseError, build_lyrics, parse_lyricsfile

from .helpers import cand
from .test_lrclib_lookup import FakeClient, FakeResp, FakeSession, rec
from .test_service import FakeMedia, snap


def _ms(fn, *a):
    t0 = time.perf_counter()
    fn(*a)
    return (time.perf_counter() - t0) * 1000


class Sec01RedosTests(unittest.TestCase):
    def test_bracket_flood_is_linear(self):
        self.assertLess(_ms(clean_title, "([" * 4096), 50)
        self.assertLess(_ms(clean_title, "Starboy " + "([" * 32768), 500)

    def test_single_bracket_case_bounded_by_cap(self):
        hostile = "(official " + "a " * 32000
        c = parse_record(rec(trackName=hostile, artistName="The Weeknd"))
        self.assertEqual(len(c.track_name), MAX_NAME)
        self.assertLess(_ms(clean_title, c.track_name), 50)

    def test_poisoned_candidate_decides_fast(self):
        c = parse_record(rec(id=9, trackName="Starboy " + "([" * 32000))
        plan = build_plan("The Weeknd", "Starboy", "Spotify.exe")
        self.assertLess(_ms(decide, [c, cand(1)], plan, 230000), 300)

    def test_regex_behaviour_unchanged(self):
        self.assertEqual(clean_title("Song (Official Video) [feat. X]")[:2], ("Song", ["X"]))


# v1.1: the lyricsfile is loaded with yaml.BaseLoader, so the old ValueError trigger (an out-of-range
# timestamp scalar) is inert text; an oversized integer in a numeric field is still rejected.
POISON_YAML = ("meta: 2001-13-45\nlines:\n- text: a\n  start_ms: " + "9" * 5000
               + "\n  end_ms: 2\n  words:\n  - text: a\n    start_ms: 1\n")


class Sec02YamlTests(unittest.TestCase):
    def test_value_errors_become_parse_errors(self):
        for y in [POISON_YAML, "lines:\n- text: a\n  start_ms: 1e3\n"]:
            with self.assertRaises(ParseError):
                parse_lyricsfile(y)
        _, lines = parse_lyricsfile("meta: 2001-13-45\nlines:\n- text: a\n  start_ms: 1\n  end_ms: 2\n")
        self.assertEqual(lines[0]["text"], "a")  # former ValueError trigger is now harmless metadata

    def test_build_falls_back_to_lrc(self):
        c = cand(word=True, lyricsfile=POISON_YAML)
        self.assertEqual(build_lyrics(c, 10000, True)[0], LINE_SYNCED)

    def test_poisoned_word_sync_duplicate_does_not_win(self):
        poisoned = rec(id=666, lyricsfile=POISON_YAML, hasWordSync=True, syncedLyrics=None, plainLyrics=None)
        legit = rec(id=1)
        out = lookup("The Weeknd", "Starboy", 230000, "Spotify.exe", FakeClient([[legit, poisoned]]))
        self.assertEqual(out.status, LINE_SYNCED)
        self.assertEqual(out.match["lrclib_id"], 1)


class Sec03RedirectTests(unittest.TestCase):
    def test_request_value_error_is_response_error(self):
        class Boom(FakeSession):
            def get(self, url, **kw):
                raise ValueError("Port could not be cast")
        with self.assertRaises(lrclib_mod.LrclibResponseError):
            LrclibClient(Boom([])).search(q="x")

    def test_parser_differential_location_refused(self):
        s = FakeSession([FakeResp(302, b"", {"Location": "https://evil.example\\@lrclib.net/api/get"})])
        with self.assertRaises(lrclib_mod.LrclibResponseError):
            LrclibClient(s).search(q="x")


class Sec04SanitizeTests(unittest.TestCase):
    def test_gsmtc_strings(self):
        v = _s("A\ud800B\x07C\x1b[31m\r\nD‮E\x00" + "x" * 1000)
        self.assertNotIn("\ud800", v)
        for ch in "\x07\x1b\r\n‮\x00":
            self.assertNotIn(ch, v)
        self.assertLessEqual(len(v), 300)
        v.encode("utf-8")  # must not raise
        self.assertEqual(_s("Beyoncé \U0001F3B5"), "Beyoncé \U0001F3B5")  # real text kept
        self.assertEqual(_s(None), "")

    def test_surrogate_title_lookup_does_not_crash(self):
        s = FakeSession([FakeResp(200, b"[]")] * 4)
        out = lookup("Art\ud800ist", "Ti\udc00tle", 200000, "Spotify.exe",
                     LrclibClient(s, bucket=TokenBucket(100, 1.0)))
        self.assertEqual(out.status, NOT_FOUND)
        self.assertTrue(s.calls)
        for url, kw in s.calls:
            requests.Request("GET", url, params=kw["params"]).prepare()  # real requests encoding: no raise

    def test_record_names_sanitized(self):
        c = parse_record(rec(trackName="Star‮boy\ud800", artistName="The\x1bWeeknd"))
        self.assertEqual(c.track_name, "Starboy�")
        self.assertEqual(c.artist_name, "The Weeknd")

    def test_cache_surrogate_key(self):
        d = Path(tempfile.mkdtemp())
        try:
            c = LyricsCache(d)
            c.open()
            payload = {"status": "not_found", "source": "lrclib", "match": None, "lines": []}
            self.assertTrue(c.put("a\ud800|b", payload))
            self.assertIsNotNone(c.get("a\ud800|b"))
            c.close()
        finally:
            shutil.rmtree(d, ignore_errors=True)


class _DripRaw:
    """urllib3-like raw stream that yields one byte per read and advances a fake clock 2 s per read."""

    def __init__(self, clock):
        self.clock = clock
        self.reads = 0

    def read1(self, amt=None, decode_content=None):
        self.reads += 1
        self.clock[0] += 2.0
        return b" "


class Sec15DeadlineTests(unittest.TestCase):
    def test_slow_drip_hits_overall_deadline(self):
        clock = [1000.0]
        resp = FakeResp(200, b"")
        resp.raw = _DripRaw(clock)
        with mock.patch.object(lrclib_mod.time, "monotonic", lambda: clock[0]):
            with self.assertRaises(LrclibNetworkError):
                LrclibClient(FakeSession([resp])).search(q="x")
        self.assertLessEqual(resp.raw.reads, 10)  # 15 s budget / 2 s per read

    def test_raw_read_errors_are_network_errors(self):
        class Bad:
            def read1(self, *a, **k):
                raise lrclib_mod.urllib3.exceptions.ProtocolError("reset")
        resp = FakeResp(200, b"")
        resp.raw = Bad()
        with self.assertRaises(LrclibNetworkError):
            LrclibClient(FakeSession([resp])).search(q="x")

    def test_service_bounds_a_blocked_lookup(self):
        gate = threading.Event()
        events = []

        def blocked_lookup(*a, **k):
            gate.wait(5)
            return LookupOutcome(LINE_SYNCED, [], None)

        media = FakeMedia()
        media.current = snap()
        d = Path(tempfile.mkdtemp())
        with mock.patch.object(service_mod, "LOOKUP_TIMEOUT_S", 0.3), \
                mock.patch.object(service_mod, "LOOKUP_DEBOUNCE_S", 0.0):
            svc = service_mod.LyricsService(lambda n, p: events.append((n, p)), d, media=media,
                                            lookup_fn=blocked_lookup, poll_interval=0.02)
            svc.start()
            try:
                end = time.monotonic() + 3
                while time.monotonic() < end and not any(n == "lyrics.loaded" and p["status"] == ERROR for n, p in events):
                    time.sleep(0.02)
                self.assertTrue(any(n == "lyrics.loaded" and p["status"] == ERROR for n, p in events))
            finally:
                gate.set()
                svc.stop()
                shutil.rmtree(d, ignore_errors=True)


class Sec05FloodTests(unittest.TestCase):
    def test_token_bucket(self):
        t = [0.0]
        b = TokenBucket(6, 10.0, now=lambda: t[0], sleep=lambda s: t.__setitem__(0, t[0] + s))
        for _ in range(6):
            self.assertTrue(b.acquire())
        self.assertEqual(t[0], 0.0)
        self.assertTrue(b.acquire())  # 7th waits ~1.67 s of fake time
        self.assertAlmostEqual(t[0], 10.0 / 6, delta=0.15)
        self.assertFalse(b.acquire(cancelled=lambda: True))
        b2 = TokenBucket(1, 100.0, now=lambda: t[0], sleep=lambda s: t.__setitem__(0, t[0] + s))
        b2.acquire()
        with self.assertRaises(LrclibNetworkError):
            b2.acquire(max_wait_s=1.0)

    def test_lookup_uses_rate_limiter_and_stops_when_cancelled(self):
        class Limited(FakeClient):
            def acquire(self, cancelled):
                return False  # e.g. cancelled while waiting for a token
        c = Limited([[rec()]])
        out = lookup("The Weeknd", "Starboy", 230000, "Spotify.exe", c)
        self.assertEqual((out.status, out.requests_made, c.calls), (NOT_FOUND, 0, []))

    def test_title_flood_is_debounced(self):
        calls = []
        lock = threading.Lock()

        def fake_lookup(artist, title, *a, **k):
            with lock:
                calls.append(title)
            return LookupOutcome(NOT_FOUND, [], None)

        media = FakeMedia()
        d = Path(tempfile.mkdtemp())
        svc = service_mod.LyricsService(lambda n, p: None, d, media=media, lookup_fn=fake_lookup, poll_interval=0.02)
        svc.start()
        try:
            for i in range(40):  # new title every 50 ms for 2 s
                media.current = snap(title=f"spam {i}")
                time.sleep(0.05)
            self.assertEqual(calls, [])  # nothing was stable for 0.7 s
            time.sleep(1.2)
            self.assertEqual(calls, ["spam 39"])
        finally:
            svc.stop()
            shutil.rmtree(d, ignore_errors=True)

    def test_not_found_rows_capped(self):
        d = Path(tempfile.mkdtemp())
        try:
            now = [0.0]
            c = LyricsCache(d, max_rows=50, now=lambda: now[0])
            c.open()
            found = {"status": "line_synced", "source": "lrclib", "match": None,
                     "lines": [{"id": 0, "text": "x", "start_ms": 0, "end_ms": 1, "words": []}]}
            for i in range(10):
                now[0] += 1
                c.put(f"real{i}", found)
            for i in range(500):
                now[0] += 1
                c.put(f"junk{i}", {"status": "not_found", "source": "lrclib", "match": None, "lines": []})
            self.assertTrue(all(c.get(f"real{i}") for i in range(10)))
            self.assertLessEqual(c.count(), 15)
            c.close()
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()


class V11FollowUpTests(unittest.TestCase):
    """v1.1: cache schema bump (YAML-coerced rows), SEC-12 size caps + clear, SEC-14 save report, SEC-18."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_v1_cached_rows_discarded(self):
        import json as _json
        import sqlite3
        from backend.cache import DB_NAME, SCHEMA_VERSION
        conn = sqlite3.connect(str(self.dir / DB_NAME))
        conn.execute("CREATE TABLE lyrics (key TEXT PRIMARY KEY, status TEXT NOT NULL, payload TEXT NOT NULL, "
                     "created_at REAL NOT NULL, accessed_at REAL NOT NULL)")
        bad = {"status": "word_synced", "source": "lrclib", "match": None,
               "lines": [{"id": 0, "text": "be the one, False", "start_ms": 0, "end_ms": 1, "words": []}]}
        conn.execute("INSERT INTO lyrics VALUES (?, ?, ?, ?, ?)", ("k", "word_synced", _json.dumps(bad), time.time(), time.time()))
        conn.commit()
        conn.close()  # user_version 0 = v1 database
        c = LyricsCache(self.dir)
        c.open()
        self.assertIsNone(c.get("k"))
        self.assertEqual(c.count(), 0)
        self.assertEqual(c._conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        c.put("k2", {"status": "not_found", "source": "lrclib", "match": None, "lines": []})
        c.close()
        c = LyricsCache(self.dir)  # reopening a current-version DB keeps rows
        c.open()
        self.assertIsNotNone(c.get("k2"))
        c.close()

    def test_total_bytes_capped_and_clear(self):
        c = LyricsCache(self.dir, max_total_bytes=200_000)
        c.open()
        line = {"id": 0, "text": "x" * 40_000, "start_ms": None, "end_ms": None, "words": []}
        for i in range(20):
            self.assertTrue(c.put(f"k{i}", {"status": "unsynced", "source": "lrclib", "match": None, "lines": [line]}))
        self.assertLessEqual(c.total_bytes(), 200_000)
        self.assertIsNotNone(c.get("k19"))  # newest kept, oldest evicted
        self.assertIsNone(c.get("k0"))
        huge = {"status": "unsynced", "source": "lrclib", "match": None,
                "lines": [dict(line, text="y" * 600_000)]}
        self.assertFalse(c.put("huge", huge))  # over MAX_PAYLOAD: reported as not saved
        self.assertTrue(c.clear())
        self.assertEqual(c.count(), 0)
        c.close()

    def test_service_clear_cache_and_failed_save_logged(self):
        media = FakeMedia()
        media.current = snap()
        huge_lines = [{"id": i, "text": "z" * 900, "start_ms": i, "end_ms": i + 1, "words": []} for i in range(1000)]
        with mock.patch.object(service_mod, "LOOKUP_DEBOUNCE_S", 0.0):
            svc = service_mod.LyricsService(lambda n, p: None, self.dir, media=media,
                                            lookup_fn=lambda *a, **k: LookupOutcome(LINE_SYNCED, huge_lines, None),
                                            poll_interval=0.02)
            with self.assertLogs("starlyrics.backend.service", level="WARNING") as logs:
                svc.start()
                time.sleep(0.5)  # ~900 KB payload exceeds MAX_PAYLOAD -> not saved -> logged
            self.assertTrue(any("not cached" in m for m in logs.output))
            self.assertTrue(svc.clear_cache())
            svc.stop()
            self.assertFalse(svc.clear_cache())

    def test_com_apartment_balanced(self):
        from backend.audio import _ComApartment
        res = {}

        def worker():
            with _ComApartment() as a:
                res["ok"] = a._ok
                res["id"] = __import__("backend.audio", fromlist=["x"]).default_render_endpoint_id()

        t = threading.Thread(target=worker)
        t.start()
        t.join(5)
        self.assertTrue(res["ok"])  # fresh thread: S_OK, paired with CoUninitialize on exit
