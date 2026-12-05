"""Unit tests for the eval scoring code (stdlib unittest; run: python -m unittest discover tests/eval)."""

import unittest

import numpy as np

from tools.eval.b3_score import lcs_pairs, offset_at
from tools.eval.features import CHROMA_FPS, FPS, align, chroma, rms_db
from tools.eval.live import media_at
from tools.eval.metrics import split_of, summarize, tokens_match, word_tokens


class Metrics(unittest.TestCase):
    def test_summarize(self):
        s = summarize([-100, 0, 50, 250, 400])
        self.assertEqual(s["n"], 5)
        self.assertAlmostEqual(s["mae"], 160.0)
        self.assertEqual(s["p50"], 100.0)
        self.assertEqual(s["w100"], 60.0)
        self.assertEqual(s["w200"], 60.0)
        self.assertEqual(s["w300"], 80.0)
        self.assertAlmostEqual(s["bias"], 120.0)

    def test_summarize_weights(self):
        # song A: 1 word err 0; song B: 3 words err 300 -> song-weighted MAE = 150
        s = summarize([0, 300, 300, 300], [1, 1 / 3, 1 / 3, 1 / 3])
        self.assertAlmostEqual(s["mae"], 150.0)
        self.assertEqual(s["w100"], 50.0)

    def test_split_stable(self):
        self.assertEqual(split_of("The Weeknd", "Blinding Lights"), split_of("the weeknd", "Blinding  Lights"))
        n = sum(split_of("a", f"t{i}") == "dev" for i in range(2000))
        self.assertTrue(1300 < n < 1500)

    def test_tokens(self):
        self.assertEqual(word_tokens("  I  said, ooh "), ["I", "said,", "ooh"])
        self.assertTrue(tokens_match(["I'm", "blinded,"], ["I'm", "blinded"]))
        self.assertFalse(tokens_match(["a", "b"], ["a"]))


class Align(unittest.TestCase):
    def _sig(self, n_s, seed=0):
        rng = np.random.default_rng(seed)
        sr = 8000
        t = np.arange(int(n_s * sr)) / sr
        x = np.zeros_like(t)
        # random notes with envelopes -> chroma + envelope structure
        for k in range(int(n_s * 3)):
            s = rng.uniform(0, n_s - 0.5)
            f = 110 * 2 ** (rng.integers(0, 36) / 12)
            m = (t >= s) & (t < s + rng.uniform(0.1, 0.4))
            x[m] += np.sin(2 * np.pi * f * t[m]) * rng.uniform(0.2, 1)
        return x.astype(np.float32), sr

    def _feats(self, x, sr):
        return {"mix_env": rms_db(x, sr), "chroma": chroma(x, sr)}

    def test_shift_sign(self):
        x, sr = self._sig(80)
        # a = media 0..60 s ; b = same audio with 7.3 s of extra intro (MV): b_media = a_media + 7.3
        intro = int(7.3 * sr)
        a = x[: 60 * sr]
        b = np.concatenate([np.zeros(intro, np.float32) + 1e-4 * np.random.default_rng(1).standard_normal(intro).astype(np.float32), x])[: 60 * sr]
        r = align(self._feats(a, sr), self._feats(b, sr), 0.0, 0.0)
        self.assertAlmostEqual(r["delta_s"], 7.3, delta=0.02)
        # captures starting at different media positions: t0 accounted for
        b2 = b[int(5 * sr):]
        r2 = align(self._feats(a, sr), self._feats(b2, sr), 0.0, 5000.0)
        self.assertAlmostEqual(r2["delta_s"], 7.3, delta=0.02)

    def test_zero(self):
        x, sr = self._sig(60, seed=3)
        r = align(self._feats(x, sr), self._feats(x, sr), 1000.0, 1000.0)
        self.assertAlmostEqual(r["delta_s"], 0.0, delta=0.011)


class Live(unittest.TestCase):
    def test_media_at(self):
        cl = [{"track_id": "t", "status": "playing", "anchor_unix_ms": 1000, "position_ms": 0, "seq": 1, "rate": 1.0},
              {"track_id": "t", "status": "playing", "anchor_unix_ms": 5000, "position_ms": 4100, "seq": 2, "rate": 1.0}]
        self.assertEqual(media_at(cl, "t", 3000), 2000)
        self.assertEqual(media_at(cl, "t", 6000), 5100)
        self.assertIsNone(media_at(cl, "x", 6000))

    def test_lcs(self):
        self.assertEqual(lcs_pairs(list("abcab"), list("xabyb")), [(0, 1), (1, 2), (4, 4)])

    def test_offset_at(self):
        s = [{"media_ms": 0, "offset_ms": 0, "state": "measuring"},
             {"media_ms": 20000, "offset_ms": 150, "state": "locked"}]
        self.assertEqual(offset_at(s, 10000), 0)
        self.assertEqual(offset_at(s, 25000), 150)


if __name__ == "__main__":
    unittest.main()


class CaptureSegments(unittest.TestCase):
    def test_silence_gap_gets_own_time_base(self):
        from tools.eval.live import Capture
        rng = np.random.default_rng(0)
        c = Capture()
        c.sr, c.ch = 1000, 1
        t = 0.0
        for i in range(10):
            t += 100
            c.chunks.append((t + rng.uniform(0, 20), np.full((100, 1), i, np.float32)))
        t += 1800  # no callbacks while silent: 1.8 s of frames never delivered
        for i in range(30):
            t += 100
            c.chunks.append((t + rng.uniform(0, 20), np.full((100, 1), 100 + i, np.float32)))
        x, w0, gaps, _ = c.slice(3000, 4000)
        self.assertEqual(gaps, 1)
        # wall 3000 ms is 200 ms into the second segment (starts at wall 2800) -> chunk value 101/102
        self.assertIn(x[0, 0], (101.0, 102.0))
        self.assertAlmostEqual(w0, 3000, delta=25)
