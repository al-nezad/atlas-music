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
    with mock.patch.dict(os.environ, {"STARLYRICS_ALIGN": mode}):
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
        for v, m in (("on", "on"), ("OFF", "off"), ("bogus", "shadow"), ("", "shadow")):
            with mock.patch.dict(os.environ, {"STARLYRICS_ALIGN": v}):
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
