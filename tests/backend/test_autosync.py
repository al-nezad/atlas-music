import importlib.util
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from backend import service as service_mod
from backend.autosync import (
    FPS, LOCKED, MEASURING, UNAVAILABLE, AutoSync, OffsetEstimator, VocalEnvelope, _Ring, band_envelope_db,
    detect_onsets, envelope_db, match_lines,
)
from backend.cache import LyricsCache
from backend.models import LINE_SYNCED, LookupOutcome

from .helpers import FIXTURES
from .test_service import FakeMedia, snap


# These tests exercise the legacy onset AutoSync; pin the global aligner to shadow mode
# (default became "on" in sync-v2) so legacy keeps driving the emitted offsets here.
import os as _os
_PREV_ALIGN = None
def setUpModule():
    global _PREV_ALIGN
    _PREV_ALIGN = _os.environ.get("STARLYRICS_ALIGN")
    _os.environ["STARLYRICS_ALIGN"] = "shadow"
def tearDownModule():
    if _PREV_ALIGN is None: _os.environ.pop("STARLYRICS_ALIGN", None)
    else: _os.environ["STARLYRICS_ALIGN"] = _PREV_ALIGN


STARTS_MS = [10_000, 14_000, 18_500, 22_000, 26_000, 29_500, 33_000, 37_000]


def synth_env(onsets_s, length_s=45.0, phrase_s=1.6, floor=-45.0, level=-12.0, seed=0):
    """dB envelope at FPS with vocal phrases starting at `onsets_s` (seconds from window start)."""
    rng = np.random.default_rng(seed)
    db = floor + rng.normal(0, 1.0, int(length_s * FPS))
    for o in onsets_s:
        a, b = int(o * FPS), int((o + phrase_s) * FPS)
        db[a:b] = level + rng.normal(0, 1.5, max(0, min(b, db.size) - a))
        db[a + 40:a + 45] = floor + 5  # a short breath inside the phrase must not create an onset
    return db


class FakeSep(VocalEnvelope):
    def __init__(self, env, mode="cuda"):
        super().__init__()
        self.env, self.mode = env, mode

    def envelope(self, x, sr):
        return (self.env if self.mode != "unavailable" else np.zeros(0)), self.mode


def make(env=None, mode="cuda", emitted=None, **kw):
    emitted = emitted if emitted is not None else []
    a = AutoSync(lambda n, p: emitted.append((n, p)), lambda: None, separator=FakeSep(env, mode), capture=False, **kw)
    a._tid = "t-1"
    return a, emitted


def window(seconds=45.0, sr=1000):
    return np.zeros((2, int(seconds * sr)), np.float32), sr


class SignalTests(unittest.TestCase):
    def test_sign_convention_vocals_200ms_after_lrc(self):
        media_start = 5.0
        env = synth_env([s / 1000 - media_start + 0.2 for s in STARTS_MS])
        a, ev = make(env)
        x, sr = window()
        p = a.process_window(x, sr, media_start, STARTS_MS)
        self.assertEqual(p["state"], LOCKED)
        self.assertAlmostEqual(p["offset_ms"], 200, delta=20)  # positive = lyrics shown later
        self.assertEqual(ev[-1], ("sync.auto", p))
        self.assertEqual(set(p), {"track_id", "offset_ms", "confidence", "lines", "state"})
        self.assertGreater(p["confidence"], 0.5)

    def test_lyrics_late_gives_negative(self):
        env = synth_env([s / 1000 - 5.0 - 0.3 for s in STARTS_MS])
        a, _ = make(env)
        p = a.process_window(*window(), 5.0, STARTS_MS)
        self.assertAlmostEqual(p["offset_ms"], -300, delta=20)

    def test_outliers_rejected_by_mad(self):
        shifts = [0.2, 0.2, 1.3, 0.18, 0.22, -0.9, 0.2, 0.21]  # two wrong matches
        env = synth_env([s / 1000 - 5.0 + d for s, d in zip(STARTS_MS, shifts)])
        a, _ = make(env)
        p = a.process_window(*window(), 5.0, STARTS_MS)
        self.assertEqual(p["state"], LOCKED)
        self.assertAlmostEqual(p["offset_ms"], 200, delta=25)

    def test_no_vocals_stays_measuring(self):
        a, ev = make(np.full(4500, -40.0) + np.random.default_rng(1).normal(0, 0.5, 4500))
        p = a.process_window(*window(), 5.0, STARTS_MS)
        self.assertTrue(p is None or p["state"] == MEASURING)  # nothing to lock on
        self.assertEqual(a._est.estimate()[0], MEASURING)
        self.assertEqual(detect_onsets(np.full(500, -30.0)).size, 0)

    def test_inconsistent_deltas_not_locked(self):
        rng = np.random.default_rng(3)
        env = synth_env([s / 1000 - 5.0 + d for s, d in zip(STARTS_MS, rng.uniform(-0.9, 1.4, 8))])
        a, _ = make(env)
        a.process_window(*window(), 5.0, STARTS_MS)
        self.assertNotEqual(a._est.estimate()[0], LOCKED)

    def test_unavailable_and_fallback_confidence(self):
        a, ev = make(None, mode="unavailable")
        p = a.process_window(*window(), 5.0, STARTS_MS)
        self.assertEqual(p["state"], UNAVAILABLE)
        env = synth_env([s / 1000 - 5.0 + 0.2 for s in STARTS_MS])
        g, _ = make(env, mode="cuda")
        f, _ = make(env, mode="fallback")
        pg = g.process_window(*window(), 5.0, STARTS_MS)
        pf = f.process_window(*window(), 5.0, STARTS_MS)
        self.assertEqual(pf["offset_ms"], pg["offset_ms"])
        self.assertLess(pf["confidence"], pg["confidence"])

    def test_emit_only_on_change_ge_40ms(self):
        env = synth_env([s / 1000 - 5.0 + 0.2 for s in STARTS_MS])
        a, ev = make(env)
        a.process_window(*window(), 5.0, STARTS_MS)
        n = len(ev)
        a.process_window(*window(), 5.0, STARTS_MS)  # same result: no new event
        self.assertEqual(len(ev), n)

    def test_clamp(self):
        e = OffsetEstimator()
        e.add(set(range(6)), {i: 1.45 + 0.01 * i for i in range(6)})
        self.assertLessEqual(e.estimate()[1], 1500)
        e = OffsetEstimator()
        e.add(set(range(5)), {i: -4.0 for i in range(5)})
        self.assertEqual(e.estimate()[1], -1500)

    def test_match_window_bounds(self):
        m = match_lines(np.array([10.0, 20.0, 30.0]), np.array([8.9, 21.4, 31.6, 29.5]))
        self.assertEqual(sorted(m), [1, 2])
        self.assertAlmostEqual(m[1], 1.4)
        self.assertAlmostEqual(m[2], -0.5)

    def test_envelopes(self):
        sr = 8000
        t = np.arange(sr * 2) / sr
        tone = np.where(t > 1.0, np.sin(2 * np.pi * 1000 * t), 0).astype(np.float32)
        e = envelope_db(tone, sr)
        self.assertEqual(e.size, 200)
        self.assertLess(e[50], e[150] - 40)
        b = band_envelope_db(tone, sr)
        self.assertLess(b[50], b[150] - 40)
        self.assertEqual(detect_onsets(np.concatenate([np.full(100, -60.0), np.full(100, -10.0)])).tolist(), [1.0])


class MappingTests(unittest.TestCase):
    def test_media_time_and_snap_trimming(self):
        a, _ = make(None)
        a.on_clock({"track_id": "t-1", "position_ms": 10_000, "anchor_unix_ms": 1_000_000, "rate": 1.0,
                    "status": "playing", "seq": 1, "kind": "snap"})
        self.assertAlmostEqual(a.media_time_s(1_005_000), 15.0)
        self.assertEqual(a._usable_start_ms(990_000, 1_010_000), 1_000_500)  # cut at the snap
        a.on_clock({"track_id": "t-1", "position_ms": 80_000, "anchor_unix_ms": 1_006_000, "rate": 1.0,
                    "status": "playing", "seq": 2, "kind": "snap"})  # seek
        self.assertAlmostEqual(a.media_time_s(1_007_000), 81.0)
        self.assertAlmostEqual(a.media_time_s(1_005_000), 15.0)  # earlier wall time uses the earlier anchor
        a.on_clock({"track_id": "t-1", "position_ms": 81_000, "anchor_unix_ms": 1_007_000, "rate": 1.0,
                    "status": "paused", "seq": 3, "kind": "snap"})
        self.assertIsNone(a._usable_start_ms(1_000_000, 1_008_000))

    def test_ring_timing_and_gap_reset(self):
        r = _Ring(1000, 2, seconds=5)
        chunk = np.ones(200 * 2, np.float32).tobytes()
        for i in range(10):  # 200 frames every 200 ms, callbacks delivered 0..30 ms late
            r.write(chunk, 10_000 + (i + 1) * 200 + (i % 3) * 15)
        x, start = r.snapshot(2.0)
        self.assertEqual(x.shape, (2, 2000))
        self.assertAlmostEqual(start, 10_000, delta=1)
        r.write(chunk, 20_000)  # 8 s gap: silence -> timeline restarted
        x, _ = r.snapshot(2.0)
        self.assertEqual(x.shape[1], 200)


@unittest.skipUnless(importlib.util.find_spec("torch") and importlib.util.find_spec("demucs"), "torch/demucs missing")
class FixtureTests(unittest.TestCase):
    """45 s loopback recording (44.1 kHz stereo float16, line starts only).

    The recording is copyrighted audio, so it is NOT in the public repo: put autosync_rec.npz in
    tests/backend/fixtures/ (gitignored) or point STARLYRICS_PRIVATE_FIXTURES at its folder to run this."""

    def test_recorded_song_offset(self):
        import os
        path = Path(os.environ.get("STARLYRICS_PRIVATE_FIXTURES", FIXTURES)) / "autosync_rec.npz"
        if not path.exists():
            self.skipTest("private fixture autosync_rec.npz not present")
        import torch
        if not torch.cuda.is_available():
            self.skipTest("no CUDA")
        d = np.load(path)
        x = d["x"].astype(np.float32)
        a, _ = make(None)
        a._sep = VocalEnvelope()
        p = a.process_window(x, int(d["sr"]), float(d["media0"]), d["starts_ms"].tolist())
        self.assertEqual(p["state"], LOCKED)
        # robust estimate is +92..+112 ms (scratch onset_probe median +177 includes two mis-matched lines)
        self.assertAlmostEqual(p["offset_ms"], 110, delta=60)
        self.assertGreaterEqual(p["lines"], 6)
        self.assertLess(a._sep.peak_mib, 1536)


class ServiceIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        p = mock.patch.object(service_mod, "LOOKUP_DEBOUNCE_S", 0.0)
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_wiring_cache_and_replay(self):
        events, lock = [], threading.Lock()

        def emit(n, p):
            with lock:
                events.append((n, p))

        lines = [{"id": i, "text": "x", "start_ms": s, "end_ms": s + 1000, "words": []} for i, s in enumerate(STARTS_MS)]
        outcome = LookupOutcome(LINE_SYNCED, lines, {"lrclib_id": 42, "artist": "A", "title": "T", "score": 1.0})
        media = FakeMedia()
        media.current = snap()
        holder = {}

        class Spy(AutoSync):
            pass

        def build(svc):
            a = Spy(svc._emit, lambda: svc._sync_info, store=svc._store_sync,
                    separator=FakeSep(synth_env([0.2 + i * 3.5 for i in range(8)])), capture=False)
            holder["a"] = a
            return a

        svc = service_mod.LyricsService(emit, self.dir, media=media, lookup_fn=lambda *a, **k: outcome,
                                        poll_interval=0.02, autosync=None)
        svc._autosync = build(svc)
        svc.start()
        try:
            end = time.monotonic() + 3
            while time.monotonic() < end and not (svc._sync_info and svc._sync_info.get("starts_ms")):
                time.sleep(0.02)
            info = svc._sync_info
            self.assertEqual(info["starts_ms"], STARTS_MS)
            self.assertEqual(info["key"], "42|77")
            self.assertTrue(holder["a"]._clock)  # clock.sync forwarded
            end = time.monotonic() + 2
            while time.monotonic() < end and not any(n == "sync.auto" for n, p in events):
                time.sleep(0.02)
            first = [p for n, p in events if n == "sync.auto"][0]
            self.assertEqual((first["state"], first["offset_ms"]), (MEASURING, 0))
            self.assertIn("sync", svc.command("app.get_state", {})["data"])
            # a lock gets stored via the cache worker
            svc._store_sync("42|77", {"offset_ms": 180, "confidence": 0.8, "lines": 6, "deltas": {"0": 0.18}})
            time.sleep(0.2)
            svc.set_auto_sync(False)
            self.assertFalse(holder["a"].enabled)
        finally:
            svc.stop()
        c = LyricsCache(self.dir)
        c.open()
        self.assertEqual(c.get_sync("42|77")["offset_ms"], 180)
        c.close()

    def test_replay_emits_cached_offset_immediately(self):
        ev = []
        info = {"track_id": "t-9", "starts_ms": STARTS_MS, "key": "42|77",
                "cached": {"offset_ms": 180, "confidence": 0.8, "lines": 6, "deltas": {"0": 0.18, "1": 0.17}}}
        a = AutoSync(lambda n, p: ev.append(p), lambda: info, separator=FakeSep(None), capture=False)
        a.start()
        try:
            end = time.monotonic() + 2
            while time.monotonic() < end and not ev:
                time.sleep(0.02)
        finally:
            a.stop()
        self.assertEqual(ev[0], {"track_id": "t-9", "offset_ms": 180, "confidence": 0.8, "lines": 6, "state": LOCKED})

    def test_disabled_reports_zero(self):
        ev = []
        a = AutoSync(lambda n, p: ev.append(p), lambda: {"track_id": "t-3", "starts_ms": STARTS_MS, "key": "k",
                                                          "cached": None}, separator=FakeSep(None), capture=False)
        a.set_enabled(False)
        a.start()
        time.sleep(0.4)
        t0 = time.monotonic()
        a.stop()
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertEqual((ev[0]["offset_ms"], ev[0]["state"]), (0, UNAVAILABLE))

    def test_cache_sync_validation(self):
        c = LyricsCache(self.dir)
        c.open()
        self.assertTrue(c.put_sync("k", {"offset_ms": 120, "confidence": 0.7, "lines": 5, "deltas": {}}))
        self.assertEqual(c.get_sync("k")["offset_ms"], 120)
        c.put_sync("bad", {"offset_ms": 99999, "deltas": {}})
        self.assertIsNone(c.get_sync("bad"))
        self.assertIsNone(c.get_sync("missing"))
        c.close()


if __name__ == "__main__":
    unittest.main()
