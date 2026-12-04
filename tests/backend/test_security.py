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


POISON_YAML = "meta: 2001-13-45\nlines:\n- text: a\n  start_ms: 1\n  end_ms: 2\n  words:\n  - text: a\n    start_ms: 1\n"


class Sec02YamlTests(unittest.TestCase):
    def test_value_errors_become_parse_errors(self):
        for y in [POISON_YAML, "lines:\n- text: a\n  start_ms: " + "9" * 5000 + "\n"]:
            with self.assertRaises(ParseError):
                parse_lyricsfile(y)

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
