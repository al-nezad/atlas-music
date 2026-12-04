import json
import unittest

import requests

from backend.lookup import lookup
from backend.lrclib import (
    USER_AGENT, LrclibClient, LrclibNetworkError, LrclibResponseError, parse_record,
)
from backend.models import ERROR, LINE_SYNCED, NOT_FOUND, UNSYNCED, WORD_SYNCED

from .helpers import FIXTURES, WORD_YAML


class FakeResp:
    def __init__(self, status=200, body=b"", headers=None, chunk=65536):
        self.status_code = status
        self._body = body
        self.headers = requests.structures.CaseInsensitiveDict(headers or {})
        self._chunk = chunk
        self.closed = False

    def iter_content(self, chunk_size=65536):
        for i in range(0, len(self._body), self._chunk):
            yield self._body[i:i + self._chunk]

    def close(self):
        self.closed = True


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, **kw):
        self.calls.append((url, kw))
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    def close(self):
        pass


def rec(**over):
    d = {"id": 1, "trackName": "Starboy", "artistName": "The Weeknd", "albumName": "Starboy", "duration": 230.0,
         "instrumental": False, "plainLyrics": "a\nb", "syncedLyrics": "[00:01.00]a\n[00:02.00]b",
         "lyricsfile": None, "hasWordSync": False}
    d.update(over)
    return d


def jbody(obj):
    return json.dumps(obj).encode()


_LRC4 = ("[00:11.00]alpha one two\n[00:15.00]bravo three four\n[00:19.00]charlie five six\n"
         "[00:23.00]delta seven eight\n")


def _word_yaml(shift, jitter=False):
    out = ["lines:"]
    for k, (t, s) in enumerate([("alpha one two", 11000), ("bravo three four", 15000),
                                ("charlie five six", 19000), ("delta seven eight", 23000)]):
        s = s + shift + ((-900 if k % 2 else 700) if jitter else 0)
        out += [f"- text: {t}", f"  start_ms: {s}", f"  end_ms: {s + 3000}", "  words:"]
        for i, w in enumerate(t.split()):
            out += [f"  - text: '{w} '", f"    start_ms: {s + 400 * i}"]
    return "\n".join(out) + "\n"


class ClientTests(unittest.TestCase):
    def test_request_hardening(self):
        s = FakeSession([FakeResp(200, jbody([rec()]))])
        out = LrclibClient(s).search(track_name="Starboy", artist_name="The Weeknd")
        self.assertEqual(out[0].id, 1)
        url, kw = s.calls[0]
        self.assertEqual(url, "https://lrclib.net/api/search")
        self.assertIs(kw["verify"], True)
        self.assertFalse(kw["allow_redirects"])
        self.assertTrue(kw["stream"])
        self.assertEqual(kw["timeout"], (4, 8))
        self.assertEqual(kw["headers"]["User-Agent"], USER_AGENT)

    def test_get_404_is_empty(self):
        s = FakeSession([FakeResp(404, b'{"code":404}')])
        self.assertEqual(LrclibClient(s).get("a", "b", 200), [])

    def test_oversize_by_header_and_by_stream(self):
        s = FakeSession([FakeResp(200, b"[]", {"Content-Length": str(3 * 1024 * 1024)})])
        with self.assertRaises(LrclibResponseError):
            LrclibClient(s).search(q="x")
        big = b"[" + b" " * (2 * 1024 * 1024 + 10) + b"]"
        s = FakeSession([FakeResp(200, big)])
        with self.assertRaises(LrclibResponseError):
            LrclibClient(s).search(q="x")

    def test_malformed_json_and_types(self):
        for body in [b"not json", b'{"a":1}', b"\xff\xfe"]:
            with self.subTest(body=body):
                with self.assertRaises(LrclibResponseError):
                    LrclibClient(FakeSession([FakeResp(200, body)])).search(q="x")
        rows = [rec(), rec(id="7"), rec(id=True), rec(trackName=5), rec(duration="230"), "x", rec(instrumental="no"),
                rec(plainLyrics=7)]
        out = LrclibClient(FakeSession([FakeResp(200, jbody(rows))])).search(q="x")
        self.assertEqual([c.id for c in out], [1])

    def test_redirects(self):
        s = FakeSession([FakeResp(302, b"", {"Location": "https://evil.example/api"})])
        with self.assertRaises(LrclibResponseError):
            LrclibClient(s).search(q="x")
        s = FakeSession([FakeResp(301, b"", {"Location": "http://lrclib.net/api/search?q=x"})])
        with self.assertRaises(LrclibResponseError):
            LrclibClient(s).search(q="x")
        # SEC-03: every 3xx is refused, including the urlsplit/urllib3 parser-differential form
        for loc in ["/api/search?q=y", "https://evil.example\\@lrclib.net/api/get", "https://lrclib.net:abc/"]:
            for code in (301, 302, 303, 307, 308):
                s = FakeSession([FakeResp(code, b"", {"Location": loc}), FakeResp(200, b"[]")])
                with self.assertRaises(LrclibResponseError):
                    LrclibClient(s).search(q="x")
                self.assertEqual(len(s.calls), 1)

    def test_network_errors(self):
        for r in [requests.ConnectionError(), requests.Timeout(), FakeResp(503), FakeResp(429)]:
            with self.subTest(r=r):
                with self.assertRaises(LrclibNetworkError):
                    LrclibClient(FakeSession([r])).search(q="x")

    def test_word_sync_flag_requires_lyricsfile(self):
        self.assertFalse(parse_record(rec(hasWordSync=True, lyricsfile=None)).has_word_sync)


class FakeClient:
    """Scripted LrclibClient replacement: list of results or exceptions per call."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def _next(self, kind, kw):
        self.calls.append((kind, kw))
        r = self.script.pop(0) if self.script else []
        if isinstance(r, Exception):
            raise r
        return [parse_record(x) for x in r]

    def get(self, **kw):
        return self._next("get", kw)

    def search(self, **kw):
        return self._next("search", kw)


class LookupTests(unittest.TestCase):
    def test_spotify_get_hit_with_upgrade_search(self):
        # word-synced upload whose line timing agrees with the duration-closest record -> word sync used
        word = rec(id=2, duration=231.0, lyricsfile=_word_yaml(0), hasWordSync=True)
        base = rec(syncedLyrics=_LRC4)
        c = FakeClient([[base], [base, word]])
        out = lookup("The Weeknd", "Starboy", 230000, "Spotify.exe", c)
        self.assertEqual(out.status, WORD_SYNCED)
        self.assertEqual(out.match["lrclib_id"], 2)
        self.assertEqual([k for k, _ in c.calls], ["get", "search"])

    def test_word_sync_with_disagreeing_timing_not_used(self):
        # Hard rule 0: the word-synced record is timed 3 s off with jitter -> keep the base timing
        word = rec(id=2, duration=231.0, lyricsfile=_word_yaml(3000, jitter=True), hasWordSync=True)
        base = rec(syncedLyrics=_LRC4)
        out = lookup("The Weeknd", "Starboy", 230000, "Spotify.exe", FakeClient([[base], [base, word]]))
        self.assertEqual((out.status, out.match["lrclib_id"]), (LINE_SYNCED, 1))
        self.assertTrue(out.hints["timing_disagree"])

    def test_consistently_shifted_words_are_retimed(self):
        word = rec(id=2, duration=231.0, lyricsfile=_word_yaml(-10000), hasWordSync=True)
        base = rec(syncedLyrics=_LRC4)
        out = lookup("The Weeknd", "Starboy", 230000, "Spotify.exe", FakeClient([[base], [base, word]]))
        self.assertEqual((out.status, out.match["lrclib_id"]), (WORD_SYNCED, 1))  # base timing, re-timed words
        self.assertEqual([l["start_ms"] for l in out.lines], [11000, 15000, 19000, 23000])
        self.assertEqual(out.lines[0]["words"][1]["start_ms"], 11400)  # +400 ms inside its line, as measured

    def test_word_synced_get_hit_stops_immediately(self):
        c = FakeClient([[rec(lyricsfile=WORD_YAML, hasWordSync=True)]])
        out = lookup("The Weeknd", "Starboy", 230000, "Spotify.exe", c)
        self.assertEqual((out.status, out.requests_made), (WORD_SYNCED, 1))

    def test_youtube_skips_get_and_caps_requests(self):
        c = FakeClient([[], [], [], [], []])
        out = lookup("TheWeekndVEVO", "The Weeknd - Starboy ft. Daft Punk (Official Video)", 274000, "MSEdge", c)
        self.assertEqual(out.status, NOT_FOUND)
        self.assertLessEqual(len(c.calls), 4)
        self.assertTrue(all(k == "search" for k, _ in c.calls))
        self.assertEqual(c.calls[0][1], {"track_name": "Starboy", "artist_name": "The Weeknd"})

    def test_youtube_real_fixture_relaxed_unsynced(self):
        rows = json.loads((FIXTURES / "starboy_get.json").read_text(encoding="utf-8"))
        c = FakeClient([[rows], [], [], []])
        out = lookup("TheWeekndVEVO", "The Weeknd - Starboy ft. Daft Punk (Official Video)", 274000, "MSEdge", c)
        self.assertEqual(out.status, UNSYNCED)
        self.assertTrue(all(l["start_ms"] is None for l in out.lines))

    def test_levitating_spotify_fixture(self):
        rows = json.loads((FIXTURES / "levitating_search.json").read_text(encoding="utf-8"))
        c = FakeClient([[], rows])
        out = lookup("Dua Lipa", "Levitating", 203000, "Spotify.exe", c)
        self.assertEqual(out.status, WORD_SYNCED)
        self.assertEqual(len(c.calls), 2)

    def test_network_error(self):
        c = FakeClient([LrclibNetworkError("timeout")])
        out = lookup("The Weeknd", "Starboy", 230000, "Spotify.exe", c)
        self.assertEqual(out.status, ERROR)
        self.assertTrue(out.network_error)
        self.assertEqual(len(c.calls), 1)

    def test_bad_response_skipped(self):
        c = FakeClient([LrclibResponseError("too large"), [rec()]])
        out = lookup("The Weeknd", "Starboy", 230000, "Spotify.exe", c)
        self.assertEqual(out.status, LINE_SYNCED)
        out = lookup("The Weeknd", "Starboy", 230000, "Spotify.exe", FakeClient([LrclibResponseError("x"), [], [], []]))
        self.assertEqual((out.status, out.degraded), (NOT_FOUND, True))

    def test_cancelled(self):
        c = FakeClient([[rec()]])
        out = lookup("The Weeknd", "Starboy", 230000, "Spotify.exe", c, cancelled=lambda: True)
        self.assertEqual(c.calls, [])
        self.assertEqual(out.status, NOT_FOUND)


if __name__ == "__main__":
    unittest.main()
