"""A8: alignment cache, confidence-driven schedule, visibility / power-profile lifecycle."""

import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from backend.align.live import align_cache_key
from backend.autosync import (
    CADENCE_LOCKED_S, CADENCE_SEARCH_S, CADENCE_STRONG_S, HIDDEN_GRACE_S, PROVISIONAL, VISIBLE_IDLE_S, AutoSync,
)
from backend.cache import LyricsCache

from .test_align_live import SliceSep, drive, scenario

REC = {"v": 1, "offset_ms": 10120, "confidence": 0.95,
       "segments": [{"t0": 8.0, "t1": 170.0, "a": 10.12, "b": 0.0, "tm": 80.0}]}


def on_autosync(info, emitted, sep=None):
    with mock.patch.dict(os.environ, {"ATLASMUSIC_ALIGN": "on"}):
        a = AutoSync(lambda n, p: emitted.append(p), lambda: info, separator=sep or SliceSep(np.zeros(1)),
                     capture=False)
    return a


class AlignCacheTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_key_depends_on_content_duration_and_version(self):
        lines = [{"start_ms": 1000, "text": "a"}, {"start_ms": 3000, "text": "b"}]
        k = align_cache_key(7, lines, 200_000)
        self.assertTrue(k.startswith("align|7|"))
        self.assertEqual(k, align_cache_key(7, [dict(l) for l in lines], 200_500))   # same 3 s bucket
        self.assertNotEqual(k, align_cache_key(7, lines, 230_000))
        self.assertNotEqual(k, align_cache_key(7, [lines[0], dict(lines[1], start_ms=3100)], 200_000))

    def test_db_round_trip_and_validation(self):
        c = LyricsCache(self.dir)
        c.open()
        key = align_cache_key(7, [{"start_ms": 1, "text": "x"}], 1000)
        self.assertTrue(c.put_align(key, REC))
        self.assertEqual(c.get_align(key)["offset_ms"], 10120)
        self.assertFalse(c.put_align("7|na", REC))  # only align| keys
        bad = dict(REC, segments=[{"t0": 0, "t1": 1, "a": "x", "b": 0, "tm": 0}])
        c.put_align(key, bad)
        self.assertIsNone(c.get_align(key))

    def test_replay_emits_cached_offset_as_provisional_immediately(self):
        emitted = []
        info = {"track_id": "t-1", "starts_ms": [8000, 12000], "ends_ms": [12000, 16000], "key": "k",
                "align_key": "align|x", "align_cached": REC, "cached": None, "media_duration_ms": 200_000}
        a = on_autosync(info, emitted)
        t0 = time.perf_counter()
        a._switch_track(info)
        self.assertLess((time.perf_counter() - t0) * 1000, 250)
        self.assertEqual((emitted[-1]["state"], emitted[-1]["offset_ms"]), (PROVISIONAL, 10120))

    def test_engine_lock_is_stored_and_replaces_cache(self):
        lines, env = scenario(offset=10.0)
        stored = []
        a, emitted = drive("on", lines, env)
        rec = a._align.cache_record()
        self.assertIsNotNone(rec)
        self.assertAlmostEqual(rec[1]["segments"][0]["a"], 10.12, delta=0.2)


class ScheduleTests(unittest.TestCase):
    def test_cadence_by_state_visibility_and_profile(self):
        lines, env = scenario(offset=10.0)
        a, _ = drive("on", lines, env)
        self.assertTrue(a._align.result.ok)
        self.assertIn(a._cadence(), (CADENCE_LOCKED_S, CADENCE_STRONG_S))
        a.set_power_profile("battery")
        self.assertIsNone(a._cadence())  # battery: no inference after the first lock
        a.set_power_profile("balanced")
        a.set_visible(False)
        self.assertIsNone(a._cadence())
        a.set_visible(True)
        a._align.result = None
        self.assertEqual(a._cadence(), CADENCE_SEARCH_S)

    def test_hidden_grace_period_sets_worker_idle_timeout(self):
        class Sep(SliceSep):
            _idle_s = VISIBLE_IDLE_S
        sep = Sep(np.zeros(1))
        a = on_autosync({}, [], sep)
        a.set_visible(False)
        self.assertEqual(sep._idle_s, HIDDEN_GRACE_S["balanced"])
        a.set_power_profile("battery")
        self.assertEqual(sep._idle_s, HIDDEN_GRACE_S["battery"])
        a.set_visible(True)
        self.assertEqual(sep._idle_s, VISIBLE_IDLE_S)

    def test_seek_kicks_a_run(self):
        a = on_autosync({}, [])
        a._tid = "t-1"
        a.on_clock({"track_id": "t-1", "kind": "snap", "status": "playing", "position_ms": 0,
                    "anchor_unix_ms": 0, "seq": 1})
        self.assertTrue(a._kick)


if __name__ == "__main__":
    unittest.main()
