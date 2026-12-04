import base64
import shutil
import tempfile
import unittest
from pathlib import Path

from backend.cache import DB_NAME, LyricsCache
from backend.clock import ClockTracker, TimelineSample
from backend.gsmtc import SessionSelector, artwork_data_uri, map_status


def lyr(status="line_synced"):
    lines = [{"id": 0, "text": "x", "start_ms": 0, "end_ms": 1, "words": []}] if status in ("line_synced", "word_synced", "unsynced") else []
    return {"track_id": "t-1", "status": status, "source": "lrclib", "match": None, "lines": lines}


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.t = 1_000_000.0

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def mk(self, **kw):
        c = LyricsCache(self.dir, now=lambda: self.t, **kw)
        c.open()
        return c

    def test_roundtrip_and_no_error_caching(self):
        c = self.mk()
        self.assertTrue(c.put("k", lyr()))
        got = c.get("k")
        self.assertEqual(got["status"], "line_synced")
        self.assertEqual(got["lines"][0]["text"], "x")
        self.assertFalse(c.put("e", lyr("error")))
        self.assertFalse(c.put("l", lyr("loading")))
        self.assertIsNone(c.get("e"))
        c.close()

    def test_sql_injection_key_is_data(self):
        c = self.mk()
        key = "a'; DROP TABLE lyrics; --"
        c.put(key, lyr())
        self.assertIsNotNone(c.get(key))
        self.assertEqual(c.count(), 1)
        c.close()

    def test_ttl(self):
        c = self.mk()
        c.put("f", lyr())
        c.put("n", lyr("not_found"))
        self.t += 2 * 86400
        self.assertIsNone(c.get("n"))
        self.assertIsNotNone(c.get("f"))
        self.t += 31 * 86400
        self.assertIsNone(c.get("f"))
        c.close()

    def test_bounded(self):
        c = self.mk(max_rows=5)
        for i in range(12):
            self.t += 1
            c.put(f"k{i}", lyr())
        self.assertEqual(c.count(), 5)
        self.assertIsNotNone(c.get("k11"))
        self.assertIsNone(c.get("k0"))
        c.close()

    def test_corrupt_file_recreated(self):
        (self.dir / DB_NAME).write_bytes(b"this is not a sqlite database" * 100)
        c = self.mk()
        self.assertIsNone(c.get("k"))
        self.assertTrue(c.put("k", lyr()))
        self.assertIsNotNone(c.get("k"))
        c.close()

    def test_invalid_payload_row_dropped(self):
        c = self.mk()
        c.put("k", lyr())
        c._conn.execute("UPDATE lyrics SET payload = ? WHERE key = ?", ("{broken", "k"))
        c._conn.commit()
        self.assertIsNone(c.get("k"))
        self.assertEqual(c.count(), 0)
        c.close()


def S(pos, upd, status="playing", rate=1.0, dur=None):
    return TimelineSample(pos, upd, status, rate, dur)


class ClockTests(unittest.TestCase):
    def setUp(self):
        self.c = ClockTracker()
        self.c.reset("t-1")
        self.now = 1_000_000_000

    def test_first_sample_snap_with_age_extrapolation(self):
        m = self.c.update(S(10_000, self.now - 1500), self.now)
        self.assertEqual((m["kind"], m["position_ms"], m["anchor_unix_ms"], m["status"]), ("snap", 11_500, self.now, "playing"))
        self.assertEqual(m["track_id"], "t-1")

    def test_stale_first_sample_clamped_to_duration(self):
        m = self.c.update(S(10_000, self.now - 600_000, dur=200_000), self.now)
        self.assertEqual(m["position_ms"], 200_000)

    def test_stale_sample_ignored_when_clock_exists(self):
        self.c.update(S(10_000, self.now), self.now)
        self.assertIsNone(self.c.update(S(50_000, self.now - 40_000), self.now + 1000))
        self.assertEqual(self.c.last_decision, "stale-ignored")

    def test_future_timestamps(self):
        m = self.c.update(S(10_000, self.now + 200), self.now)  # clamp to age 0
        self.assertEqual(m["position_ms"], 10_000)
        self.assertIsNone(self.c.update(S(99_000, self.now + 5000), self.now + 100))
        self.assertEqual(self.c.last_decision, "future-rejected")
        c2 = ClockTracker(); c2.reset("t-2")
        m = c2.update(S(5000, self.now + 5000), self.now)  # no clock yet: receipt time
        self.assertEqual((m["position_ms"], m["anchor_unix_ms"]), (5000, self.now))

    def test_ignore_slew_snap_seek(self):
        self.c.update(S(0, self.now), self.now)
        t = self.now + 10_000
        self.assertIsNone(self.c.update(S(10_030, t), t))  # 30 ms: ignore
        m = self.c.update(S(10_200, t + 1), t + 1)  # ~200 ms: slew
        self.assertEqual(m["kind"], "slew")
        m = self.c.update(S(10_700, t + 2), t + 2)  # ~500 ms: snap
        self.assertEqual((m["kind"], self.c.last_decision), ("snap", "error"))
        m = self.c.update(S(60_000, t + 3), t + 3)  # forward seek
        self.assertEqual((m["kind"], self.c.last_decision), ("snap", "seek"))
        m = self.c.update(S(59_700, t + 4), t + 4)  # backwards 300 ms while playing = seek
        self.assertEqual((m["kind"], self.c.last_decision), ("snap", "seek"))

    def test_dedupe(self):
        self.c.update(S(0, self.now), self.now)
        self.assertIsNone(self.c.update(S(0, self.now), self.now + 5000))
        self.assertEqual(self.c.last_decision, "dup")

    def test_pause_freeze_and_resume_snap(self):
        self.c.update(S(0, self.now), self.now)
        t = self.now + 5000
        m = self.c.update(S(5000, t, "paused", 0.0), t + 60_000)  # paused: exact position, no age extrapolation
        self.assertEqual((m["status"], m["position_ms"], m["kind"]), ("paused", 5000, "snap"))
        self.assertEqual(self.c.predicted(t + 120_000), 5000)
        self.assertIsNone(self.c.update(S(5000, t + 1, "paused"), t + 70_000))
        m = self.c.update(S(9000, t + 2, "paused"), t + 71_000)  # seek while paused
        self.assertEqual(m["position_ms"], 9000)
        r = t + 100_000
        m = self.c.update(S(9000, r), r)
        self.assertEqual((m["status"], m["kind"], m["position_ms"]), ("playing", "snap", 9000))

    def test_resume_short_pause_with_unchanged_sample(self):
        self.c.update(S(5000, self.now - 100, "paused"), self.now)
        m = self.c.update(S(5000, self.now - 100, "playing"), self.now + 10_000)  # 10 s pause, same sample
        self.assertEqual((m["position_ms"], m["kind"], self.c.last_decision), (5000, "snap", "resume-stale"))

    def test_resume_with_stale_sample_keeps_frozen_position(self):
        self.c.update(S(5000, self.now, "paused"), self.now)
        later = self.now + 25 * 60_000
        m = self.c.update(S(5000, self.now, "playing"), later)  # same sample, now "playing"
        self.assertEqual((m["position_ms"], m["status"]), (5000, "playing"))

    def test_rate_none_or_zero(self):
        m = self.c.update(S(0, self.now, rate=None), self.now)
        self.assertEqual(m["rate"], 1.0)
        self.assertEqual(self.c.update(S(0, self.now + 1, rate=0.0), self.now + 1), None)

    def test_heartbeat_and_seq_monotonic_across_tracks(self):
        seqs = [self.c.update(S(0, self.now), self.now)["seq"]]
        self.assertIsNone(self.c.heartbeat(self.now + 1000))
        hb = self.c.heartbeat(self.now + 2000)
        self.assertEqual((hb["position_ms"], hb["kind"]), (2000, "slew"))
        seqs.append(hb["seq"])
        self.c.reset("t-2")
        self.assertIsNone(self.c.heartbeat(self.now + 5000))
        seqs.append(self.c.update(S(0, self.now + 5000), self.now + 5000)["seq"])
        self.assertEqual(seqs, sorted(set(seqs)))
        self.assertEqual(self.c.latest["track_id"], "t-2")


class GsmtcPureTests(unittest.TestCase):
    def test_artwork(self):
        jpg = b"\xff\xd8\xff\xe0" + b"0" * 100
        self.assertTrue(artwork_data_uri(jpg).startswith("data:image/jpeg;base64,"))
        png = b"\x89PNG\r\n\x1a\n" + b"0" * 10
        self.assertEqual(artwork_data_uri(png), "data:image/png;base64," + base64.b64encode(png).decode())
        self.assertIsNone(artwork_data_uri(b"GIF89a....."))
        self.assertIsNone(artwork_data_uri(b"<svg onload=alert(1)>"))
        self.assertIsNone(artwork_data_uri(None))
        self.assertIsNone(artwork_data_uri(b"\xff\xd8\xff" + b"0" * (2 * 1024 * 1024)))

    def test_status_map(self):
        self.assertEqual([map_status(i) for i in (4, 5, 2, 0, 99, None)],
                         ["playing", "paused", "changing", "stopped", "unknown", "unknown"])

    def test_priority_playing_wins(self):
        s = SessionSelector()
        self.assertEqual(s.choose([("Spotify.exe", "paused"), ("MSEdge", "playing")], "Spotify.exe", 0), "MSEdge")

    def test_current_paused_then_most_recent_paused(self):
        s = SessionSelector()
        s.choose([("A", "playing"), ("B", "paused")], None, 0)
        self.assertEqual(s.choose([("A", "paused"), ("B", "paused")], "B", 1000), "B")  # current session if paused
        self.assertEqual(s.choose([("A", "paused"), ("B", "paused")], None, 2000), "A")  # most recently active
        self.assertIsNone(s.choose([("A", "stopped")], None, 3000))
        self.assertIsNone(s.choose([], None, 4000))

    def test_most_recently_started_with_flip_guard(self):
        s = SessionSelector()
        self.assertEqual(s.choose([("A", "playing"), ("B", "paused")], None, 0), "A")
        self.assertEqual(s.choose([("A", "playing"), ("B", "playing")], None, 5000), "B")  # B started later
        # A restarts 1 s later -> would win, but guard keeps B for 3 s after the last switch
        s.choose([("A", "paused"), ("B", "playing")], None, 5500)
        self.assertEqual(s.choose([("A", "playing"), ("B", "playing")], None, 6000), "B")
        self.assertEqual(s.choose([("A", "playing"), ("B", "playing")], None, 8100), "A")

    def test_deterministic(self):
        runs = []
        for _ in range(3):
            s = SessionSelector()
            runs.append([s.choose([("A", "playing"), ("B", "playing")], "B", t) for t in (0, 100, 200)])
        self.assertEqual(runs[0], runs[1])
        self.assertEqual(runs[1], runs[2])


if __name__ == "__main__":
    unittest.main()
