"""AutoSync <-> global aligner wiring (shadow / on / off) and the separation worker client."""

import os
import sys
import unittest
from unittest import mock

import numpy as np

from backend.align import live as align_live
from backend.align.live import AlignLive
from backend.align.synth import feats_for, make_song
from backend.autosync import LOCKED, AutoSync, VocalEnvelope

FPS = 100


class SliceSep(VocalEnvelope):
    """Returns the slice of a precomputed media-time envelope for the window being analysed."""

    def __init__(self, env):
        super().__init__()
        self.env, self.mode, self.start_s = env, "cuda", 0.0
        self.last_onset = None

    def envelope(self, x, sr):
        a = int(round(self.start_s * FPS))
        n = int(round(x.shape[-1] / sr * FPS))
        return self.env[a:a + n].copy(), "cuda"


def scenario(offset=10.0, seed=1, media_len=200):
    rng = np.random.default_rng(seed)
    lines = make_song(rng)
    f = feats_for(rng, lines, lambda t: t + offset if t + offset >= 0 else None, media_len)
    return lines, f["vocal_db"]


def drive(mode, lines, env, upto_s=120, window_s=20, every_s=8, sr=1000):
    emitted = []
    sep = SliceSep(env)
    info = {"track_id": "t-1", "starts_ms": [l["start_ms"] for l in lines],
            "ends_ms": [l["end_ms"] for l in lines], "key": "k", "cached": None, "media_duration_ms": 200_000}
    with mock.patch.dict(os.environ, {"ATLASMUSIC_ALIGN": mode}):
        a = AutoSync(lambda n, p: emitted.append((n, p)), lambda: info, separator=sep, capture=False)
    a._switch_track(info)
    x = np.zeros((2, window_s * sr), np.float32)
    t = window_s
    while t <= upto_s:
        sep.start_s = t - window_s
        a.process_window(x, sr, t - window_s, info["starts_ms"], info["ends_ms"])
        t += every_s
    return a, emitted


class LiveWiringTests(unittest.TestCase):
    def test_shadow_logs_but_emits_exactly_like_legacy(self):
        lines, env = scenario()
        a, emitted = drive("shadow", lines, env)
        b, emitted_off = drive("off", lines, env)
        self.assertEqual(emitted, emitted_off)  # shadow never changes what the app sees
        self.assertTrue(a._align.history)
        last = a._align.history[-1]
        self.assertTrue(last["ok"], last)
        self.assertAlmostEqual(last["offset_now_ms"], 10_120, delta=150)
        self.assertEqual(b._align.history, [])

    def test_on_mode_drives_sync_auto_with_segment_offset(self):
        lines, env = scenario(offset=10.0)
        a, emitted = drive("on", lines, env)
        locked = [p for n, p in emitted if n == "sync.auto" and p["state"] == LOCKED]
        self.assertTrue(locked)
        self.assertAlmostEqual(locked[-1]["offset_ms"], 10_120, delta=150)
        self.assertEqual(set(locked[-1]), {"track_id", "offset_ms", "confidence", "lines", "state"})
        self.assertTrue(a._align.sparse())

    def test_stale_generation_dropped(self):
        al = AlignLive("shadow")
        al.reset(1, {"track_id": "a", "starts_ms": [1000, 3000, 6000], "ends_ms": [3000, 6000, 9000]})
        self.assertTrue(al.add_window(1, np.full(500, -30.0), None, 0.0))
        al.reset(2, {"track_id": "b", "starts_ms": [1000, 3000, 6000], "ends_ms": [3000, 6000, 9000]})
        self.assertFalse(al.add_window(1, np.full(500, -30.0), None, 0.0))
        self.assertEqual(al.track.covered_s, 0.0)
        self.assertIsNone(al.run(1, 5.0))

    def test_mode_from_env(self):
        for v, m in (("on", "on"), ("OFF", "off"), ("shadow", "shadow"), ("bogus", "on"), ("", "on")):
            with mock.patch.dict(os.environ, {"ATLASMUSIC_ALIGN": v}):
                self.assertEqual(align_live.mode_from_env(), m)

    def test_autosync_module_does_not_import_torch(self):
        import subprocess
        code = ("import sys; import backend.autosync as a; s = a._default_separator(); "
                "print('torch' in sys.modules, type(s).__name__)")
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                             cwd=os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
        self.assertEqual(out.stdout.split(), ["False", "SeparatorProcess"], out.stderr[-500:])


if __name__ == "__main__":
    unittest.main()


class RingDropTests(unittest.TestCase):
    """Regression (QA v0 gap bug): frames lost mid-capture must never be stamped with the old time base."""
    SR, CH, N = 48000, 2, 1024

    def feed(self, ring, plan, rng):
        """plan: list of (n_callbacks, frames_per_callback, frames_lost_before). Returns true wall of every frame
        (as a function) by tracking the real stream time."""
        t_stream = 0.0  # seconds of real audio time elapsed
        frame_wall = {}  # frames_total -> true wall ms of that frame
        total = 0
        for count, fpc, lost in plan:
            t_stream += lost / self.SR  # audio that was played but never reached us
            for _ in range(count):
                wall = 1_000_000 + (t_stream + fpc / self.SR) * 1000 + rng.uniform(0, 8)  # late, never early
                total += fpc
                frame_wall[total] = 1_000_000 + (t_stream + fpc / self.SR) * 1000
                ring.write(np.zeros(fpc * self.CH, np.float32).tobytes(), wall)
                t_stream += fpc / self.SR
        return total, frame_wall

    def check(self, plan):
        from backend.autosync import _Ring
        rng = np.random.default_rng(0)
        ring = _Ring(self.SR, self.CH, seconds=25)
        total, frame_wall = self.feed(ring, plan, rng)
        x, start_wall = ring.snapshot(20.0)
        n = x.shape[1]
        true_end = frame_wall[total]
        true_start = true_end - n / self.SR * 1000
        self.assertLess(abs(start_wall - true_start), 30.0, (start_wall - true_start, n / self.SR))
        return ring, n

    def test_two_second_stall_with_lost_frames(self):
        # 10 s normal, then 2 s of frames lost while callbacks stalled, then 8 s normal
        ring, n = self.check([(470, self.N, 0), (375, self.N, 2 * self.SR)])
        self.assertGreaterEqual(ring.gaps + ring.steps, 1)
        self.assertLessEqual(n / self.SR, 8.1)  # the snapshot does not reach back across the break

    def test_two_second_drop_without_timing_gap(self):
        # frames silently lost while callbacks keep their cadence: 2 s lost spread over 200 callbacks
        plan = [(470, self.N, 0)] + [(1, self.N, 480)] * 200 + [(300, self.N, 0)]
        ring, n = self.check(plan)
        self.assertGreaterEqual(ring.steps, 1)

    def test_overflow_flag_restarts(self):
        from backend.autosync import _Ring
        ring = _Ring(self.SR, self.CH, seconds=25)
        for k in range(100):
            ring.write(np.zeros(self.N * self.CH, np.float32).tobytes(), 1e6 + k * 21.33, overflow=(k == 50))
        self.assertEqual(ring.overflows, 1)
        self.assertEqual(ring.total, 50 * self.N)  # only the overflowing callback and later

    def test_jitter_alone_never_restarts(self):
        from backend.autosync import _Ring
        rng = np.random.default_rng(1)
        ring = _Ring(self.SR, self.CH, seconds=25)
        for k in range(2000):  # ~43 s with up to 120 ms callback latency spikes
            late = rng.uniform(0, 5) + (rng.uniform(0, 120) if rng.random() < 0.03 else 0)
            ring.write(np.zeros(self.N * self.CH, np.float32).tobytes(), 1e6 + (k + 1) * self.N / self.SR * 1000 + late)
        self.assertEqual(ring.steps + ring.gaps, 0)


class OnModeTests(unittest.TestCase):
    def test_states_within_contract_and_segment_crossing(self):
        rng = np.random.default_rng(1)
        lines = make_song(rng)

        def cut(t):
            if t < 70:
                return t + 10
            return None if t < 90 else t - 10
        env = feats_for(rng, lines, cut, 200)["vocal_db"]
        a, emitted = drive("on", lines, env, upto_s=190)
        states = {p["state"] for n, p in emitted if n == "sync.auto"}
        self.assertTrue(states <= {"measuring", "provisional", "locked", "unavailable"}, states)
        # the poll-loop publisher follows the playback position across the edit
        before = a._align_publish(40.0)
        after = a._align_publish(150.0)
        self.assertIsNotNone(before)
        self.assertIsNotNone(after)
        self.assertAlmostEqual(before["offset_ms"], 10_120, delta=200)
        self.assertAlmostEqual(after["offset_ms"], -9_880, delta=200)

    def test_rejection_after_emitting_falls_back_to_measuring(self):
        lines, env = scenario()
        a, emitted = drive("on", lines, env)
        a._align.result = None  # engine loses everything (e.g. new evidence rejected it)
        a._legacy_now = ("measuring", 0, 0.0, 0)
        p = a._align_publish(100.0)
        self.assertEqual((p["state"], p["offset_ms"]), ("measuring", 0))


class OnModeLegacyNeverLocksTests(unittest.TestCase):
    def test_legacy_lock_is_not_published_in_on_mode(self):
        from tests.backend.test_autosync import STARTS_MS, FakeSep, synth_env
        media_start = 5.0
        env = synth_env([s / 1000 - media_start + 0.2 for s in STARTS_MS])
        emitted = []
        with mock.patch.dict(os.environ, {"ATLASMUSIC_ALIGN": "on"}):
            a = AutoSync(lambda n, p: emitted.append(p), lambda: None, separator=FakeSep(env), capture=False)
        a._tid = "t-1"
        a._align.offset_now = lambda t: None  # engine has nothing
        x = np.zeros((2, 45 * 1000), np.float32)
        for _ in range(3):
            a.process_window(x, 1000, media_start, STARTS_MS)
        self.assertTrue(emitted)
        self.assertTrue(all(p["state"] != LOCKED and p["offset_ms"] == 0 for p in emitted), emitted)
        # the same input in legacy-only mode does lock (so the test exercises a real legacy lock)
        emitted2 = []
        with mock.patch.dict(os.environ, {"ATLASMUSIC_ALIGN": "off"}):
            b = AutoSync(lambda n, p: emitted2.append(p), lambda: None, separator=FakeSep(env), capture=False)
        b._tid = "t-1"
        for _ in range(3):
            b.process_window(x, 1000, media_start, STARTS_MS)
        self.assertTrue(any(p["state"] == LOCKED for p in emitted2))


class VersionSwitchTests(unittest.TestCase):
    def test_alternative_that_fits_the_audio_is_requested(self):
        rng = np.random.default_rng(3)
        good = make_song(rng)
        env = feats_for(rng, good, lambda t: t + 4.0, 200)["vocal_db"]
        bad = make_song(np.random.default_rng(77))  # a timing version that does not fit this audio
        switches = []
        sep = SliceSep(env)
        info = {"track_id": "t-1", "starts_ms": [l["start_ms"] for l in bad], "ends_ms": [l["end_ms"] for l in bad],
                "key": "k", "cached": None, "media_duration_ms": 200_000,
                "hints": {"alternatives": [{"lrclib_id": 2, "status": "line_synced", "lines": good,
                                            "match": {"lrclib_id": 2}, "lrc_duration_ms": None}]}}
        with mock.patch.dict(os.environ, {"ATLASMUSIC_ALIGN": "on"}):
            a = AutoSync(lambda n, p: None, lambda: info, separator=sep, capture=False,
                         on_switch=lambda tid, alt: switches.append((tid, alt["lrclib_id"])))
        a._switch_track(info)
        x = np.zeros((2, 20 * 1000), np.float32)
        for t in range(20, 161, 8):
            sep.start_s = t - 20
            a.process_window(x, 1000, t - 20, info["starts_ms"], info["ends_ms"])
            if switches:
                break
        self.assertEqual(switches[:1], [("t-1", 2)])

    def test_no_switch_when_shown_version_fits(self):
        rng = np.random.default_rng(3)
        good = make_song(rng)
        env = feats_for(rng, good, lambda t: t + 4.0, 200)["vocal_db"]
        other = make_song(np.random.default_rng(77))
        switches = []
        sep = SliceSep(env)
        info = {"track_id": "t-1", "starts_ms": [l["start_ms"] for l in good], "ends_ms": [l["end_ms"] for l in good],
                "key": "k", "cached": None, "media_duration_ms": 200_000,
                "hints": {"alternatives": [{"lrclib_id": 9, "status": "line_synced", "lines": other,
                                            "match": {"lrclib_id": 9}, "lrc_duration_ms": None}]}}
        with mock.patch.dict(os.environ, {"ATLASMUSIC_ALIGN": "on"}):
            a = AutoSync(lambda n, p: None, lambda: info, separator=sep, capture=False,
                         on_switch=lambda tid, alt: switches.append(alt["lrclib_id"]))
        a._switch_track(info)
        x = np.zeros((2, 20 * 1000), np.float32)
        for t in range(20, 161, 8):
            sep.start_s = t - 20
            a.process_window(x, 1000, t - 20, info["starts_ms"], info["ends_ms"])
        self.assertEqual(switches, [])
