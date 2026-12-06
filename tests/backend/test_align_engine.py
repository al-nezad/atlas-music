"""Global alignment engine on synthetic songs (backend/align).

The synthetic vocal envelopes come from backend.align.synth, whose generative model is independent of the
aligner's template (late + jittered onsets, random phrase lengths, dropped lines, ad-libs, bleed). Passing
here is necessary, not sufficient: real audio is evaluated with backend.align.evaluate.
"""

import unittest

import numpy as np

from backend.align.engine import Params, align
from backend.align.synth import feats_for, make_song, truncate

BIAS = 0.12  # synth singers start 120 ms after the LRC line on average


def song(seed, mapping, media_len, **kw):
    rng = np.random.default_rng(seed)
    lines = make_song(rng, **kw)
    return lines, feats_for(rng, lines, mapping, media_len)


def seg_at(res, t_media):
    return res.segment_at_media(t_media)


class GlobalOffsetTests(unittest.TestCase):
    def check_constant(self, offset, media_len=200, seeds=(1, 2, 3)):
        for seed in seeds:
            mp = (lambda t: t + offset if t + offset >= 0 else None)
            lines, f = song(seed, mp, media_len)
            r = align(f, lines, media_duration_s=media_len)
            self.assertTrue(r.ok, (seed, r.summary()))
            locked = [s for s in r.segments if s.locked]
            self.assertEqual(len(locked), 1, r.summary())
            s = locked[0]
            self.assertLessEqual(abs(s.offset_at(s.lyr_t0) - (offset + BIAS)), 0.1, s.as_dict())
            self.assertEqual(s.b, 0.0)

    def test_intro_plus_10s(self):
        self.check_constant(10.0)

    def test_trimmed_intro_minus_5s(self):
        self.check_constant(-5.0, media_len=180)

    def test_tempo_097(self):
        lines, f = song(4, lambda t: t / 0.97, 215)
        r = align(f, lines, media_duration_s=215)
        self.assertTrue(r.ok, r.summary())
        self.assertAlmostEqual(r.rate, 1.03, places=2)
        # every line mapped within 250 ms of the truth (t/0.97 + bias)
        errs = []
        for s in r.segments:
            for i in range(s.first, s.last + 1):
                t = lines[i]["start_ms"] / 1000
                errs.append(t + s.offset_at(t) - (t / 0.97 + BIAS))
        self.assertLess(np.percentile(np.abs(errs), 90), 0.25, np.round(errs, 2))

    def test_cut_20s_in_the_middle_is_piecewise(self):
        def cut(t):
            if t < 70:
                return t + 10
            if t < 90:
                return None  # 20 s of the song removed from the video
            return t - 10
        lines, f = song(1, cut, 190)
        r = align(f, lines, media_duration_s=190)
        locked = [s for s in r.segments if s.locked]
        self.assertGreaterEqual(len(locked), 2, r.summary())
        before = seg_at(r, 40.0)
        after = seg_at(r, 150.0)
        self.assertAlmostEqual(before.offset_at(before.lyr_t0), 10 + BIAS, delta=0.15)
        self.assertAlmostEqual(after.offset_at(after.lyr_t0), -10 + BIAS, delta=0.15)
        self.assertGreaterEqual(int(r.line_deleted.sum()), 2)
        # nothing inside the cut region is mapped with confidence
        for s in locked:
            self.assertFalse(70 < s.lyr_t0 < 89, s.as_dict())

    def test_repeated_chorus_full_song(self):
        for seed in (5, 6):
            lines, f = song(seed, lambda t: t + 7, 200, repeats=3)
            r = align(f, lines, media_duration_s=200)
            self.assertTrue(r.ok)
            s = seg_at(r, 100.0)
            self.assertAlmostEqual(s.offset_at(s.lyr_t0), 7 + BIAS, delta=0.15)

    def test_repeated_chorus_partial_window_never_aliases(self):
        """Only a stretch around the 2nd chorus is captured (seek): lock at the right offset or not at all."""
        for seed in (5, 6, 7):
            lines, f = song(seed, lambda t: t + 7, 200, repeats=3)
            chorus2 = [l["start_ms"] / 1000 for l in lines if l["text"].startswith("chorus")][4]
            for span in (20, 35, 50):
                g = truncate(f, chorus2 + 7 + span / 2, start_s=chorus2 + 7 - span / 2)
                r = align(g, lines, media_duration_s=200)
                for s in r.segments:
                    if s.locked:
                        self.assertAlmostEqual(s.offset_at(s.lyr_t0), 7 + BIAS, delta=0.3,
                                               msg=(seed, span, s.as_dict()))


class RejectTests(unittest.TestCase):
    def test_noise_only_rejects(self):
        rng = np.random.default_rng(0)
        lines = make_song(rng)
        for db in (-60 + rng.normal(0, 3, 20000), -30 + rng.normal(0, 8, 20000)):
            r = align({"t0": 0.0, "fps": 100, "vocal_db": db}, lines, media_duration_s=200)
            self.assertFalse(r.ok, r.summary())

    def test_bursty_noise_rejects(self):
        """Structured but unrelated activity (random bursts) must not lock."""
        rng = np.random.default_rng(1)
        lines = make_song(rng)
        db = -60 + rng.normal(0, 2, 20000)
        t = 0
        while t < 19000:
            n = int(rng.uniform(50, 400))
            db[t:t + n] = -22 + rng.normal(0, 2, min(n, 20000 - t))
            t += n + int(rng.uniform(30, 300))
        r = align({"t0": 0.0, "fps": 100, "vocal_db": db}, lines, media_duration_s=200)
        self.assertFalse(r.ok, r.summary())

    def test_wrong_song_lyrics_reject(self):
        locks = 0
        for seed in range(10, 22):
            _, f = song(seed, lambda t: t + 5, 200)
            other = make_song(np.random.default_rng(seed + 500))
            locks += align(f, other, media_duration_s=200).ok
        self.assertLessEqual(locks, 1)  # synthetic songs share one structure: a harsh null

    def test_evenly_spaced_lines_short_audio_rejects(self):
        lines, f = song(3, lambda t: t + 6, 200, even=True)
        for upto in (20, 25, 30):
            r = align(truncate(f, upto), lines, media_duration_s=200)
            for s in r.segments:
                if s.locked:
                    self.assertAlmostEqual(s.offset_at(s.lyr_t0), 6 + BIAS, delta=0.3)

    def test_too_little_audio(self):
        lines, f = song(1, lambda t: t, 200)
        r = align(truncate(f, 6), lines)
        self.assertFalse(r.ok)
        self.assertEqual(r.reason, "too_little_audio")


class ProgressiveTests(unittest.TestCase):
    def test_prefixes_never_lock_wrong(self):
        """The 'fixes one song, breaks another' metric: at no prefix may a lock be > 300 ms off."""
        locked_at = []
        for seed in (21, 22, 23, 24):
            rng = np.random.default_rng(seed)
            off = float(rng.uniform(-4, 20))
            lines, f = song(seed, lambda t, o=off: t + o if t + o >= 0 else None, 200)
            first = None
            for p in range(20, 201, 20):
                r = align(truncate(f, p), lines, media_duration_s=200)
                s = r.segment_at_media(p - 1)
                if s is None:
                    continue
                t_lyr = p - 1 - s.a
                self.assertLessEqual(abs(s.offset_at(t_lyr) - (off + BIAS)), 0.3, (seed, p, s.as_dict()))
                first = first or p
            locked_at.append(first)
        self.assertTrue(all(x is not None and x <= 120 for x in locked_at), locked_at)

    def test_unknown_is_not_silence(self):
        """A capture gap (seek / pause) between known stretches must not pull the alignment."""
        lines, f = song(2, lambda t: t + 10, 200)
        g = dict(f, vocal_db=f["vocal_db"].copy())
        g["vocal_db"][6000:11000] = np.nan
        r = align(g, lines, media_duration_s=200)
        self.assertTrue(r.ok)
        for s in r.segments:
            if s.locked:
                self.assertAlmostEqual(s.offset_at(s.lyr_t0), 10 + BIAS, delta=0.15)

    def test_runtime_budget(self):
        lines, f = song(1, lambda t: t + 10, 240)
        r = align(f, lines, media_duration_s=240, params=Params())
        self.assertLess(r.elapsed_ms, 2000)


if __name__ == "__main__":
    unittest.main()


class CusumTests(unittest.TestCase):
    def test_cusum_recovers_an_edit_the_viterbi_refuses(self):
        """With edits made prohibitively expensive in the Viterbi, the residual CUSUM still finds the cut."""
        def cut(t):
            if t < 70:
                return t + 10
            return None if t < 90 else t - 10
        lines, f = song(1, cut, 190)
        P = Params(p_jump=1e6, p_del_enter=1e6, cusum=True)
        r = align(f, lines, media_duration_s=190, params=P)
        after = [s for s in r.segments if s.lyr_t0 <= 120 <= s.lyr_t1 and s.n_obs >= 4]
        before = [s for s in r.segments if s.lyr_t0 <= 40 <= s.lyr_t1 and s.n_obs >= 4]
        self.assertTrue(after and before, r.summary())
        self.assertAlmostEqual(after[0].offset_at(after[0].lyr_t0), -10 + BIAS, delta=0.3)
        self.assertAlmostEqual(before[0].offset_at(before[0].lyr_t0), 10 + BIAS, delta=0.3)
        r0 = align(f, lines, media_duration_s=190, params=Params(p_jump=1e6, p_del_enter=1e6))
        self.assertFalse(any(s.lyr_t0 <= 40 <= s.lyr_t1 and abs(s.offset_at(40) - (10 + BIAS)) < 0.3
                             for s in r0.segments))  # control: the Viterbi alone misses the first part


class DigitalSilenceTests(unittest.TestCase):
    def test_preroll_zeros_do_not_kill_vocal_evidence(self):
        """Live v1.0.6: a block of -120 dB frames (pre-roll / capture gap) made every run no_vocal_evidence."""
        lines, f = song(2, lambda t: t + 4.0, 200)
        db = f["vocal_db"].copy()
        db[:900] = -120.0  # 9 s of digital silence at the start of the capture
        db[9000:9300] = -120.0
        g = dict(f, vocal_db=db)
        from backend.align.features import prepare
        self.assertTrue(prepare(g).has_vocals)
        # the live failure: dense separated vocals (60 % loud / 37.5 % quiet) plus 2.5 % exact-zero frames ->
        # Otsu split "zeros vs everything" (upper cluster 97.5 %) -> no_vocal_evidence
        rng = np.random.default_rng(0)
        n = 20000
        d2 = np.where(rng.random(n) < 0.6, rng.normal(-25, 3, n), rng.normal(-40, 3, n))
        d2[:500] = -120.0
        self.assertTrue(prepare({"t0": 0.0, "fps": 100, "vocal_db": d2}).has_vocals)
        r = align(g, lines, media_duration_s=200)
        self.assertTrue(r.ok, r.summary())
        s = r.segment_at_media(100.0)
        self.assertAlmostEqual(s.offset_at(s.lyr_t0), 4.0 + BIAS, delta=0.2)
